"""The OS sandbox for commands (rein.sandbox): the policy by kind of command, the backends' arguments, what a
sandboxed command can and can't do (where this machine has a sandbox), and that a project's config can only
make it stricter."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from rein import sandbox
from rein.config import ConfigError, load_settings
from rein.paths import rein_home
from rein.tools.shell import Bash, BashInput

from .conftest import POSIX, tool_ctx, write_config

BACKEND = sandbox.detect()[0]
needs_sandbox = pytest.mark.skipif(BACKEND is None, reason=f"no OS sandbox here: {sandbox.detect()[1]}")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder with keys in it, outside the project, and a temporary folder of its own beside it
    (pytest's tmp_path is under the real one, which commands may write: a home there would be too)."""
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(systmp))
    monkeypatch.setenv("TMPDIR", str(systmp))
    h = tmp_path / "home"
    (h / ".ssh").mkdir(parents=True)
    (h / ".ssh" / "id_ed25519").write_text("PRIVATE KEY\n")
    (h / ".netrc").write_text("machine example.com password hunter2\n")
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))  # (Path.home() on Windows)
    return h


# ---------------------------------------------------------------------------- the policy (pure)


def test_read_only_commands_write_nothing_reach_nothing_and_see_no_credentials(
    home: Path, tmp_path: Path
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    p = sandbox.policy(root=root, read_only=True, strict=False, home=home)
    assert root.resolve() not in p.writable and p.network is False
    assert {(home / ".ssh").resolve(), (home / ".netrc").resolve()} <= set(p.hidden)
    assert rein_home().resolve() in p.hidden  # rein's keys, sessions and memory


def test_approved_commands_write_in_the_workspace_and_keep_your_credentials(
    home: Path, tmp_path: Path
) -> None:
    root, extra = tmp_path / "proj", tmp_path / "shared"
    root.mkdir()
    extra.mkdir()
    (home / ".cache").mkdir()
    rein_home().mkdir(parents=True, exist_ok=True)
    (rein_home() / ".env").write_text("ANTHROPIC_API_KEY=x\n")
    p = sandbox.policy(
        root=root,
        read_only=False,
        strict=False,
        extra_dirs=[extra],
        writable=["~/.cache", "~/missing"],
        home=home,
    )
    assert {root.resolve(), extra.resolve(), (home / ".cache").resolve()} <= set(p.writable)
    assert p.network and (home / ".ssh").resolve() not in p.hidden  # (git push needs your key)
    assert p.hidden == ((rein_home() / ".env").resolve(),)  # rein's own keys are never a command's business
    strict = sandbox.policy(root=root, read_only=False, strict=True, network=False, home=home)
    assert (home / ".ssh").resolve() in strict.hidden and strict.network is False


def test_what_a_command_works_in_is_never_hidden(home: Path) -> None:
    root = home / ".ssh" / "work"  # (odd, but then hiding ~/.ssh would empty the project)
    root.mkdir()
    p = sandbox.policy(root=root, read_only=False, strict=True, home=home)
    assert (home / ".ssh").resolve() not in p.hidden


def test_the_backends_arguments(tmp_path: Path) -> None:
    w, hidden_dir, hidden_file = tmp_path / "w", tmp_path / "secrets", tmp_path / "token"
    w.mkdir()
    hidden_dir.mkdir()
    hidden_file.write_text("x")
    p = sandbox.Policy((w,), (hidden_dir, hidden_file), network=False)
    argv = sandbox.wrap(["bash", "-c", "true"], sandbox.Backend("bubblewrap", "/usr/bin/bwrap"), p)
    assert (
        argv[-4:] == ["--", "bash", "-c", "true"] and "--unshare-net" in argv and "--unshare-pid" not in argv
    )
    isolated = sandbox.wrap(
        ["true"], sandbox.Backend("bubblewrap", "bwrap"), sandbox.Policy((), (), True, own_pids=True)
    )
    assert "--unshare-pid" in isolated and isolated[isolated.index("--proc") + 1] == "/proc"
    # the read-only root first, then what is writable, then what is hidden (later mounts win)
    assert argv.index("--ro-bind") < argv.index("--bind") < argv.index("--tmpfs")
    assert (
        argv[argv.index("--tmpfs") + 1] == str(hidden_dir)
        and ["--ro-bind", "/dev/null", str(hidden_file)] == argv[-7:-4]
    )
    profile = sandbox.sbpl(sandbox.Policy((Path('/tmp/a "b"'),), (), network=True))
    assert '(subpath "/tmp/a \\"b\\"")' in profile and "(deny network*)" not in profile  # (quotes escaped)
    assert profile.index("(deny file-write*)") < profile.index("(allow file-write*")  # (the last rule wins)


def test_off_and_strict(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert sandbox.for_command(["true"], mode="off", root=tmp_path, read_only=True) == ["true"]
    monkeypatch.setattr(sandbox, "detect", lambda: (None, "no sandbox in this test"))
    assert sandbox.for_command(["true"], mode="auto", root=tmp_path, read_only=True) == ["true"]
    with pytest.raises(sandbox.SandboxUnavailable, match="strict"):
        sandbox.for_command(["true"], mode="strict", root=tmp_path, read_only=False)
    assert "refused" in sandbox.describe("strict")


@POSIX
async def test_strict_without_a_sandbox_runs_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sandbox, "detect", lambda: (None, "no sandbox in this test"))
    ctx = tool_ctx(tmp_path)
    ctx.settings.shell.sandbox = "strict"
    r = await Bash().run(BashInput(command=f"touch {tmp_path / 'made'}"), ctx)
    assert r.is_error and "Not run" in r.content and not (tmp_path / "made").exists()


# ---------------------------------------------------------------------------- a project can only tighten it


def test_a_projects_config_can_tighten_the_sandbox_never_loosen_it(project: Path, rein_home: Path) -> None:
    (rein_home / "config.toml").write_text('[shell]\nsandbox = "auto"\nsandbox_network = false\n')
    write_config(project, '[shell]\nsandbox = "strict"\n')
    assert load_settings(project, trusted=True).shell.sandbox == "strict"
    for weaker, what in (
        ('[shell]\nsandbox = "off"\n', "stricter"),
        ('[shell]\nsandbox_writable = ["~"]\n', "your own config"),
        ("[shell]\nsandbox_network = true\n", "your own config"),
    ):
        write_config(project, weaker)
        with pytest.raises(ConfigError, match=what):
            load_settings(project, trusted=True)


# ---------------------------------------------------------------------------- live, where there is a sandbox


def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)


@needs_sandbox
def test_a_read_only_command_can_change_nothing_and_send_nothing(home: Path, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "data.txt").write_text("keep me\n")
    script = (
        "echo gone > data.txt; rm -f data.txt; "
        "cat ~/.ssh/id_ed25519 ~/.netrc; "
        f"{sys.executable} -c 'import socket; socket.create_connection((\"1.1.1.1\", 53), timeout=3)'; "
        "echo ok > $TMPDIR/scratch.txt && echo wrote-tmp"
    )
    env_tmp = Path(os.environ.get("TMPDIR", "/tmp"))
    argv = sandbox.for_command(["sh", "-c", script], mode="auto", root=root, read_only=True)
    out = _run(argv, root)
    text = out.stdout + out.stderr
    assert (root / "data.txt").read_text() == "keep me\n"
    assert "PRIVATE KEY" not in text and "hunter2" not in text
    assert "wrote-tmp" in text and env_tmp.exists()  # the temporary folder stays usable
    assert "Traceback" in text  # no network: the connection failed


@needs_sandbox
def test_an_approved_command_writes_only_in_the_workspace(home: Path, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    rein_home().mkdir(parents=True, exist_ok=True)
    (rein_home() / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-secret\n")
    script = (
        "echo built > out.txt; echo nope > ~/.bashrc; "
        f"cat {rein_home() / '.env'}; cat ~/.ssh/id_ed25519; true"
    )
    argv = sandbox.for_command(["sh", "-c", script], mode="auto", root=root, read_only=False, writable=[])
    out = _run(argv, root)
    assert (root / "out.txt").read_text() == "built\n"
    assert not (home / ".bashrc").exists()  # outside the workspace: read-only
    assert "sk-ant-secret" not in out.stdout  # rein's own keys, hidden
    assert "PRIVATE KEY" in out.stdout  # your ssh key stays usable by what you approved


@needs_sandbox
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc and PID namespaces are bubblewrap's")
def test_a_command_sees_the_machines_processes_but_not_reins_environment(tmp_path: Path) -> None:
    """ps and lsof are how a host is diagnosed (the ops pack), so processes stay visible; the environment and
    memory of rein and the shells it came from (where exported API keys live) don't."""
    me, parent = os.getpid(), os.getppid()
    script = (
        f"ps -e -o pid= | grep -qw {me} && echo sees-rein; "
        f"cat /proc/{me}/environ >/dev/null 2>&1 || echo env-hidden; "
        f"cat /proc/{parent}/environ >/dev/null 2>&1 || echo parent-hidden; "
        f"head -c1 /proc/{me}/mem >/dev/null 2>&1 || echo mem-hidden"
    )
    out = _run(
        sandbox.for_command(["sh", "-c", script], mode="auto", root=tmp_path, read_only=True), tmp_path
    )
    assert out.stdout.split() == ["sees-rein", "env-hidden", "parent-hidden", "mem-hidden"]
    strict = sandbox.for_command(
        ["sh", "-c", f"ls /proc/{me} >/dev/null 2>&1 || echo alone"],
        mode="strict",
        root=tmp_path,
        read_only=False,
    )
    assert _run(strict, tmp_path).stdout.split() == ["alone"]  # strict: a PID namespace of its own


@needs_sandbox
@POSIX
async def test_the_bash_tool_runs_in_it(tmp_path: Path, home: Path) -> None:
    ctx = tool_ctx(tmp_path)
    listing = await Bash().run(BashInput(command="ls -a ~/.ssh"), ctx)  # read-only: runs without asking
    assert "id_ed25519" not in listing.content  # hidden from it
    env = await Bash().run(BashInput(command=f"cat /proc/{os.getpid()}/environ"), ctx)
    assert "HOME=" not in env.content  # rein's environment stays out of reach
    made = await Bash().run(BashInput(command="echo x > made.txt"), ctx)  # approved: the project is writable
    assert not made.is_error and (tmp_path / "made.txt").exists()
