"""The OS sandbox around agent commands (bosun.sandbox): policy, backends, verdicts, and live runs where
the platform has a working sandbox (bubblewrap on Linux, sandbox-exec on macOS)."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import pytest

from bosun import sandbox
from bosun.config import ConfigError, Settings, load_settings
from bosun.core.permissions import Decision, PermissionEngine, Rule
from bosun.tools.checks import RunChecks, RunChecksInput
from bosun.tools.shell import SANDBOX_ALLOWED, Bash, BashInput

from .conftest import git, tool_ctx

LIVE, WHY_NOT = sandbox.find_backend()
live = pytest.mark.skipif(LIVE is None, reason=f"no working sandbox here: {WHY_NOT}")


def _settings(**sb: Any) -> Settings:
    return Settings.model_validate({"sandbox": {"mode": "on", **sb}})


def _bash_args(command: str, **kw: Any) -> BashInput:
    return BashInput(command=command, **kw)


@pytest.fixture
def fake_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend bubblewrap works (verdict tests run nothing)."""
    monkeypatch.setattr(sandbox, "find_backend", lambda exclude=(): ("bwrap", "/usr/bin/bwrap"))


@pytest.fixture
def no_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sandbox, "find_backend", lambda exclude=(): (None, "bubblewrap (bwrap) is not installed")
    )


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    git("init", "-q", cwd=root)
    (root / "a.txt").write_text("a\n")
    return root


# ------------------------------------------------------------------------------------------ configuration


def test_sandbox_is_set_in_your_config_only(tmp_path: Path, bosun_home: Path) -> None:
    root = tmp_path / "p"
    (root / ".bosun").mkdir(parents=True)
    (bosun_home / "config.toml").write_text('[sandbox]\nmode = "required"\nauto_allow = true\n')
    s = load_settings(root)
    assert s.sandbox.mode == "required" and s.sandbox.auto_allow
    # a repository can't switch it off (or widen it) for you
    (root / ".bosun" / "config.toml").write_text('[sandbox]\nmode = "off"\n')
    with pytest.raises(ConfigError, match=r"\[sandbox\] can only be set in"):
        load_settings(root)


def test_status_wording_and_flags(fake_backend: None) -> None:
    assert sandbox.status(Settings()).describe() == "off"
    on = sandbox.status(_settings(auto_allow=True))
    assert on.active and on.auto_allows and "commands run without asking" in on.describe()
    # the network makes auto-allow pointless: what a command reads could leave the machine
    net = sandbox.status(_settings(auto_allow=True, network=True))
    assert net.active and not net.auto_allows and "network on" in net.describe()


def test_status_when_unavailable(no_backend: None) -> None:
    on = sandbox.status(_settings())
    assert on.broken and not on.active and "commands run unsandboxed" in on.describe()
    req = sandbox.status(_settings(mode="required"))
    assert "every command is refused" in req.describe()


# ------------------------------------------------------------------------------------------ policy


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    (h / ".ssh").mkdir(parents=True)
    (h / ".ssh" / "id_ed25519").write_text("key\n")
    (h / ".netrc").write_text("machine x\n")
    (h / ".bashrc").write_text("# rc\n")
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    return h


def test_policy_writable_protected_and_hidden(tmp_path: Path, home: Path, bosun_home: Path) -> None:
    root = _repo(tmp_path)
    (root / ".env").write_text("X=1\n")
    extra = tmp_path / "extra"
    extra.mkdir()
    s = Settings.model_validate(
        {
            "sandbox": {"mode": "on", "writable": [str(extra)], "hidden": ["private"]},
            "permissions": {"additional_dirs": [str(tmp_path / "missing")]},
        }
    )
    (root / "private").mkdir()
    pol = sandbox.policy(s, root, backend="bwrap")
    assert pol.writable == (root.resolve(), extra.resolve())  # (a missing directory can't be mounted)
    gitdir = (root / ".git").resolve()
    assert {gitdir / "hooks", gitdir / "config", root.resolve() / ".env"} <= set(pol.protected)
    assert root.resolve() / ".bosun" not in pol.protected  # bwrap: only what exists
    hidden = set(pol.hidden)
    assert {bosun_home.resolve(), (home / ".ssh").resolve(), (home / ".netrc").resolve()} <= hidden
    assert (root / "private").resolve() in hidden
    assert (home / ".aws").resolve() not in hidden  # (doesn't exist: nothing to mount over)
    # Seatbelt rules cover paths that don't exist yet, so creating one is refused too
    mac = sandbox.policy(s, root, backend="seatbelt")
    assert root.resolve() / ".bosun" in mac.protected and (home / ".aws").resolve() in mac.hidden


def test_policy_never_hides_the_project(tmp_path: Path, home: Path) -> None:
    root = home / ".ssh" / "work"  # a project inside a hidden directory stays visible
    root.mkdir()
    pol = sandbox.policy(_settings(), root, backend="bwrap")
    assert (home / ".ssh").resolve() not in pol.hidden


def test_project_containing_home_keeps_dotfiles_read_only(tmp_path: Path, home: Path) -> None:
    pol = sandbox.policy(_settings(), tmp_path, backend="bwrap")  # the project contains the home directory
    assert (home / ".bashrc").resolve() in pol.protected
    assert (home / ".ssh").resolve() not in pol.protected  # (hidden instead)
    assert (home / ".ssh").resolve() in pol.hidden


def test_submodule_hooks_are_protected(tmp_path: Path) -> None:
    sub = _repo(tmp_path / "s")
    git("add", ".", cwd=sub)
    git("commit", "-qm", "init", cwd=sub)
    root = _repo(tmp_path)
    git("submodule", "add", "-q", str(sub), "lib", cwd=root)
    pol = sandbox.policy(_settings(), root, backend="seatbelt")
    module = (root / ".git" / "modules" / "lib").resolve()
    assert module / "hooks" in pol.protected and module / "config" in pol.protected
    # and the directories above them can't be moved aside (shallowest first; never the project itself)
    gitdir = (root / ".git").resolve()
    assert list(pol.pinned[:3]) == [gitdir, gitdir / "modules", module]
    assert root.resolve() not in pol.pinned


@pytest.mark.skipif(os.name == "nt", reason="bubblewrap is Linux-only (POSIX paths)")
def test_bwrap_argv_mount_order(tmp_path: Path) -> None:
    w, prot, hid = tmp_path / "w", tmp_path / "w" / ".git" / "hooks", tmp_path / "h"
    prot.mkdir(parents=True)
    hid.mkdir()
    pol = sandbox.Policy((w,), (prot,), (hid, tmp_path / "f"), False, (Path("/run/x.sock"),))
    a = sandbox.bwrap_argv("/usr/bin/bwrap", pol, ["bash", "-c", "true"], cwd=w, scratch=tmp_path)
    assert "--share-net" not in a and "--unshare-all" in a and "--die-with-parent" in a
    at = {k: i for i, k in enumerate(a)}

    def pos(*seq: str) -> int:
        return next(i for i in range(len(a)) if a[i : i + len(seq)] == list(seq))

    # the system read-only first, then the private /tmp, then writable roots, then what stays read-only
    # inside them, then what is hidden; the command last
    order = [
        pos("--ro-bind", "/", "/"),
        pos("--tmpfs", "/tmp"),
        pos("--bind", str(w), str(w)),
        pos("--ro-bind", str(prot), str(prot)),
        pos("--tmpfs", str(hid)),
        pos("--ro-bind", "/dev/null", str(tmp_path / "f")),
        pos("--ro-bind", "/dev/null", "/run/x.sock"),
        at["--"],
    ]
    assert order == sorted(order)
    assert a[-3:] == ["bash", "-c", "true"]
    net = sandbox.bwrap_argv("b", sandbox.Policy((w,), (), (), True), ["x"], cwd=w, scratch=tmp_path)
    assert "--share-net" in net


def test_seatbelt_profile_takes_paths_as_parameters() -> None:
    odd = Path('/Users/a b/") (allow file-write* (subpath "/')
    pol = sandbox.Policy((odd,), (odd / ".git" / "hooks",), (Path("/Users/x/.ssh"),), False)
    profile, params = sandbox.seatbelt_profile(pol, temp_dirs=[Path("/private/tmp")])
    assert str(odd) not in profile and str(odd) in params.values()  # no path can change the profile's syntax
    lines = profile.splitlines()
    allow = next(i for i, ln in enumerate(lines) if ln.startswith("(allow file-write*"))
    protect = next(i for i, ln in enumerate(lines) if ln.startswith("(deny file-write* (subpath"))
    assert lines.index("(deny file-write*)") < allow < protect  # later rules win
    assert "(deny network*)" in lines and any(ln.startswith("(deny file-read* file-write*") for ln in lines)
    on, _ = sandbox.seatbelt_profile(sandbox.Policy((odd,), (), (), True))
    assert "(deny network*)" not in on


# ------------------------------------------------------------------------------------------ verdicts


def test_outside_sandbox_is_offered_only_when_configured() -> None:
    assert "outside_sandbox" not in Bash().definition()["input_schema"]["properties"]
    assert "outside_sandbox" in Bash(sandbox_field=True).definition()["input_schema"]["properties"]


def test_auto_allow_runs_contained_commands_without_asking(tmp_path: Path, fake_backend: None) -> None:
    s = _settings(auto_allow=True)
    ctx = tool_ctx(tmp_path, s)
    eng = ctx.permissions
    bash = Bash(sandbox_field=True)
    for cmd in ("npm install", "touch x && make build", "echo hi > out.txt"):
        check = eng.evaluate(bash, _bash_args(cmd), ctx)
        assert check.decision is Decision.ALLOW and check.reason == SANDBOX_ALLOWED, cmd
    assert eng.evaluate(bash, _bash_args("ls"), ctx).reason == ""  # read-only stays read-only
    # what the classifier can't read, or warns about, still asks
    for cmd in ("echo $(whoami)", "rm -rf ~", "echo `id`"):
        assert eng.evaluate(bash, _bash_args(cmd), ctx).decision is Decision.ASK, cmd
    # asking to leave the sandbox asks, and says so
    out = eng.evaluate(bash, _bash_args("npm install", outside_sandbox=True), ctx)
    assert out.decision is Decision.ASK and out.title.endswith("(outside the sandbox)")


def test_leaving_the_sandbox_asks_even_when_a_rule_or_mode_would_allow_the_command(
    tmp_path: Path, fake_backend: None
) -> None:
    # The rule (or bypass mode) was given for the command contained, not with all of the user's privileges.
    s = Settings.model_validate(
        {"sandbox": {"mode": "on"}, "permissions": {"allow": ["bash(npm run build)"]}}
    )
    ctx = tool_ctx(tmp_path, s)
    eng, bash = ctx.permissions, Bash(sandbox_field=True)
    assert eng.evaluate(bash, _bash_args("npm run build"), ctx).decision is Decision.ALLOW  # contained
    out = eng.evaluate(bash, _bash_args("npm run build", outside_sandbox=True), ctx)
    assert out.decision is Decision.ASK and out.always_ask and out.suggest is None
    eng.set_mode("bypass")
    assert eng.evaluate(bash, _bash_args("npm run build", outside_sandbox=True), ctx).decision is Decision.ASK
    eng.deny.append(Rule.parse("bash(npm run build)"))  # a deny rule still refuses it outright
    assert (
        eng.evaluate(bash, _bash_args("npm run build", outside_sandbox=True), ctx).decision is Decision.DENY
    )


async def test_a_failure_preparing_the_sandbox_leaves_nothing_behind(
    tmp_path: Path, fake_backend: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))

    def broken(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("wrap failed")

    monkeypatch.setattr(sandbox, "wrap", broken)
    root = tmp_path / "proj"
    root.mkdir()
    # (no allowlist: its proxy listens on a Unix socket, which the pretended bubblewrap would need from a
    # platform that has short Unix socket paths; the same cleanup closes it)
    ctx = tool_ctx(root, _settings())
    with pytest.raises(RuntimeError):
        await Bash(sandbox_field=True).execute(_bash_args("true"), ctx)
    assert list(temp.iterdir()) == []  # no scratch directory, marker or proxy socket left


def test_auto_allow_needs_the_network_off(tmp_path: Path, fake_backend: None) -> None:
    ctx = tool_ctx(tmp_path, _settings(auto_allow=True, network=True))
    check = ctx.permissions.evaluate(Bash(), _bash_args("npm install"), ctx)
    assert check.decision is Decision.ASK and check.title.endswith("(in the sandbox)")


def test_deny_rules_and_plan_mode_still_come_first(tmp_path: Path, fake_backend: None) -> None:
    s = Settings.model_validate(
        {"sandbox": {"mode": "on", "auto_allow": True}, "permissions": {"deny": ["bash(git push:*)"]}}
    )
    ctx = tool_ctx(tmp_path, s)
    assert ctx.permissions.evaluate(Bash(), _bash_args("git push origin x"), ctx).decision is Decision.DENY
    plan = tool_ctx(tmp_path, s, mode="plan")
    assert plan.permissions.evaluate(Bash(), _bash_args("make build"), plan).decision is Decision.DENY
    assert plan.permissions.evaluate(Bash(), _bash_args("ls"), plan).decision is Decision.ALLOW


def test_required_refuses_leaving_and_running_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "find_backend", lambda exclude=(): ("bwrap", "/usr/bin/bwrap"))
    ctx = tool_ctx(tmp_path, _settings(mode="required"))
    out = ctx.permissions.evaluate(Bash(), _bash_args("make", outside_sandbox=True), ctx)
    assert out.decision is Decision.DENY and "can't run outside it" in out.reason
    monkeypatch.setattr(sandbox, "find_backend", lambda exclude=(): (None, "bwrap is not installed"))
    for cmd in ("ls", "make"):
        out = ctx.permissions.evaluate(Bash(), _bash_args(cmd), ctx)
        assert out.decision is Decision.DENY and "unavailable here" in out.reason


async def test_required_and_unavailable_runs_nothing(tmp_path: Path, no_backend: None) -> None:
    ctx = tool_ctx(tmp_path, _settings(mode="required"))
    res = await Bash().run(_bash_args("touch made"), ctx)
    assert res.is_error and "required" in str(res.content) and not (tmp_path / "made").exists()


async def test_on_but_unavailable_runs_as_before(tmp_path: Path, no_backend: None) -> None:
    if shutil.which("bash") is None:
        pytest.skip("no bash")
    ctx = tool_ctx(tmp_path, _settings())
    assert "outside the sandbox" not in ctx.permissions.evaluate(Bash(), _bash_args("make"), ctx).title
    res = await Bash().run(_bash_args("touch made"), ctx)
    assert not res.is_error and (tmp_path / "made").exists()


def test_audit_records_why_a_command_ran(tmp_path: Path, fake_backend: None) -> None:
    eng = PermissionEngine(_settings(auto_allow=True), tmp_path, persist=False)
    ctx = tool_ctx(tmp_path, _settings(auto_allow=True), engine=eng)
    assert eng.evaluate(Bash(), _bash_args("make"), ctx).reason == SANDBOX_ALLOWED


# ------------------------------------------------------------------------------------------ live


@pytest.fixture
def outside_dir() -> Any:
    """A directory outside the project and outside every temporary directory (macOS lets sandboxed
    commands write its per-user temporary directory)."""
    d = Path.home() / f".bosun-sandbox-test-{uuid.uuid4().hex[:8]}"
    d.mkdir()
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


async def _run(ctx: Any, command: str, **kw: Any) -> str:
    res = await Bash(sandbox_field=True).run(_bash_args(command, **kw), ctx)
    return str(res.content)


@live
async def test_live_writes_stay_in_the_project(tmp_path: Path, outside_dir: Path) -> None:
    root = _repo(tmp_path)
    ctx = tool_ctx(root, _settings())
    out = await _run(ctx, f"touch made && touch {outside_dir}/escaped; echo done")
    assert (root / "made").exists() and not (outside_dir / "escaped").exists(), out
    assert "done" in out
    # the same command outside the sandbox (the user approved it) reaches the directory
    await _run(ctx, f"touch {outside_dir}/escaped", outside_sandbox=True)
    assert (outside_dir / "escaped").exists()


@live
async def test_live_git_works_but_its_hooks_and_config_stay(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    ctx = tool_ctx(root, _settings())
    out = await _run(
        ctx,
        "export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1; "
        "git add a.txt && git -c user.name=t -c user.email=t@t commit -qm one && echo committed; "
        "echo 'touch PWNED' > .git/hooks/post-checkout; echo '[core]' >> .git/config; "
        "echo X=1 > .mcp.json; mkdir -p .bosun && echo '[hooks]' > .bosun/config.toml; true",
    )
    assert "committed" in out, out
    assert git("log", "--oneline", cwd=root).strip().endswith("one")
    assert not (root / ".git" / "hooks" / "post-checkout").exists()
    assert "[core]\n[core]" not in (root / ".git" / "config").read_text()
    if LIVE == "seatbelt":  # (bwrap can only protect what exists: bosun's trust pin covers new files)
        assert not (root / ".mcp.json").exists() and not (root / ".bosun" / "config.toml").exists()


@live
async def test_live_protected_paths_cant_be_moved_aside(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    ctx = tool_ctx(root, _settings())
    # rename the git directory and put a writable one (or a gitdir file naming the old one) in its place
    await _run(
        ctx,
        "mv .git .git-old; mkdir -p .git/hooks; echo 'touch PWNED' > .git/hooks/pre-commit; "
        "rm -rf .git/hooks; mv .git/hooks .git/h2; printf 'gitdir: .git-old\\n' > .git; true",
    )
    assert not (root / ".git-old").exists() and not (root / ".git" / "h2").exists()
    assert (root / ".git").is_dir() and (root / ".git" / "config").is_file()
    assert not (root / ".git" / "hooks" / "pre-commit").exists()
    assert git("rev-parse", "--git-dir", cwd=root).strip() == ".git"


@live
async def test_live_hidden_paths_and_tracked_cwd(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "private").mkdir()
    (root / "private" / "token.txt").write_text("HIDDEN-VALUE\n")
    (root / "sub").mkdir()
    ctx = tool_ctx(root, _settings(hidden=["private"]))
    out = await _run(ctx, "cat private/token.txt; cd sub && pwd")
    assert "HIDDEN-VALUE" not in out
    assert ctx.cwd.resolve() == (root / "sub").resolve()  # the working directory still carries over


@live
async def test_live_no_network(tmp_path: Path) -> None:
    ctx = tool_ctx(tmp_path, _settings())
    py = shutil.which("python3") or sys.executable
    code = "import socket; socket.create_connection(('1.1.1.1', 53), timeout=3); print('CONN' + 'ECTED')"
    out = await _run(ctx, f'{py} -c "{code}"')
    assert "CONNECTED" not in out and "ran in the sandbox" in out  # (a failed command gets the note)


@live
async def test_live_auto_allowed_commands_get_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghs_value_for_test")
    ctx = tool_ctx(tmp_path, _settings(auto_allow=True))
    out = await _run(ctx, "printenv GH_TOKEN > got.txt; cat got.txt")
    assert "ghs_value_for_test" not in out


@live
async def test_live_timeout_still_kills_the_tree(tmp_path: Path) -> None:
    ctx = tool_ctx(tmp_path, _settings())
    res = await Bash().run(_bash_args("sleep 30 & sleep 30", timeout=1), ctx)
    assert res.is_error and "timed out" in str(res.content)


@live
async def test_live_run_checks_is_sandboxed(tmp_path: Path, outside_dir: Path) -> None:
    s = Settings.model_validate({"sandbox": {"mode": "on"}, "checks": {"test": f"touch {outside_dir}/x"}})
    ctx = tool_ctx(tmp_path, s)
    res = await RunChecks().run(RunChecksInput(check="test"), ctx)
    assert not (outside_dir / "x").exists()
    assert "with bash and outside_sandbox: true" in str(res.content)


@live
async def test_live_users_own_commands_are_not_sandboxed(tmp_path: Path, outside_dir: Path) -> None:
    ctx = tool_ctx(tmp_path, _settings(mode="required"))
    await Bash(for_user=True).run(_bash_args(f"touch {outside_dir}/mine"), ctx)
    assert (outside_dir / "mine").exists()


@live
@pytest.mark.skipif(LIVE != "bwrap", reason="Linux: sockets under /run and other processes")
async def test_live_linux_masks_sockets_and_processes(tmp_path: Path) -> None:
    import socket

    run = Path("/run")
    if not os.access(run, os.W_OK):
        pytest.skip("can't create a socket under /run")
    path = run / f"bosun-test-{uuid.uuid4().hex[:8]}.sock"
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(path))
    srv.listen()
    try:
        ctx = tool_ctx(tmp_path, _settings())
        py = shutil.which("python3") or sys.executable
        code = f"import socket; s=socket.socket(socket.AF_UNIX); s.connect('{path}'); print('CONN' + 'ECTED')"
        out = await _run(ctx, f"{py} -c \"{code}\"; ls /proc | grep -c '^[0-9]'")
        assert "CONNECTED" not in out
        assert int(out.split("Exit code")[0].strip().splitlines()[-1]) < 10  # only the sandbox's processes
    finally:
        srv.close()
        path.unlink(missing_ok=True)


# ------------------------------------------------------------------------------------------ frontends


async def test_runtime_offers_the_field_and_reports_a_missing_sandbox(
    make_runtime: Any, bosun_home: Path, no_backend: None
) -> None:
    (bosun_home / "config.toml").write_text('[sandbox]\nmode = "on"\n')
    rt = await make_runtime()
    bash = rt.registry.get("bash")
    assert bash is not None and "outside_sandbox" in bash.definition()["input_schema"]["properties"]
    assert any("on but unavailable" in n and "commands run unsandboxed" in n for n in rt.startup_notes())


async def test_runtime_without_a_sandbox_is_unchanged(make_runtime: Any) -> None:
    rt = await make_runtime()
    bash = rt.registry.get("bash")
    assert bash is not None and "outside_sandbox" not in bash.definition()["input_schema"]["properties"]
    assert rt.startup_notes() == [] and rt.sandbox_status().describe() == "off"


def test_cli_flag_sets_the_mode() -> None:
    from bosun.cli import _overrides, _parser

    assert _overrides(_parser().parse_args(["--sandbox", "required"]))["sandbox"] == {"mode": "required"}
    assert "sandbox" not in _overrides(_parser().parse_args([]))


@pytest.mark.skipif(os.name == "nt", reason="Unix sockets and symlink loops")
def test_policy_survives_symlink_loops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    run = tmp_path / "run"
    (run / "udev" / "watch").mkdir(parents=True)
    os.symlink("29", run / "udev" / "watch" / "29")  # a link to itself, as /run/udev/watch has them
    os.symlink("loop-b", tmp_path / "loop-a")
    os.symlink("loop-a", tmp_path / "loop-b")
    sock_path = run / "app.sock"
    if len(str(sock_path)) > 100:
        pytest.skip("temporary path too long for a Unix socket")
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(sock_path))
    monkeypatch.setattr(sandbox, "_SOCKET_DIRS", (str(run),))
    try:
        root = _repo(tmp_path)
        s = _settings(hidden=[str(tmp_path / "loop-a")], writable=[str(tmp_path / "loop-b")])
        pol = sandbox.policy(s, root, backend="bwrap")
        assert sock_path in pol.sockets
    finally:
        srv.close()
