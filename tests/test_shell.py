"""The bash tool running commands: working directory, output, encodings, process groups, environment."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from rein import sandbox, textio
from rein.config import Settings
from rein.core.permissions import Decision, PermissionEngine
from rein.tools.shell import (
    Bash,
    BashInput,
    find_bash,
    wrap_command,
)

from .conftest import (
    POSIX,
    runtime_ctx,
    tool_ctx,
)


def _dead(pid: int) -> bool:
    """Killed processes may linger as zombies when PID 1 doesn't reap orphans (containers)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        return open(f"/proc/{pid}/stat").read().split()[2] == "Z"
    except OSError:
        return True


@POSIX
async def test_output_exit_code_and_cwd_persistence(tmp_path):
    (tmp_path / "sub").mkdir()
    ctx, bash = tool_ctx(tmp_path), Bash()
    r = await bash.run(BashInput(command="echo hello; echo err >&2; exit 3"), ctx)
    assert "hello" in r.content and "err" in r.content and "Exit code: 3" in r.content
    r = await bash.run(BashInput(command="cd sub && pwd"), ctx)
    assert ctx.cwd == (tmp_path / "sub").resolve()
    r = await bash.run(BashInput(command="pwd"), ctx)
    assert str(tmp_path / "sub") in r.content


def _running(args: str) -> bool:
    """Whether a live process has exactly this command line. By command line, not by the pid the command
    printed: inside the OS sandbox a command has a PID namespace of its own (rein.sandbox)."""
    out = subprocess.run(["ps", "-A", "-o", "args="], capture_output=True, text=True, check=True).stdout
    return any(line.strip() == args for line in out.splitlines())


def _kill_running(args: str) -> None:
    """Kill the processes with exactly this command line, by their host pids (never a pid a command
    printed: inside the sandbox that names another process out here)."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,args="], capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        pid, _, rest = line.strip().partition(" ")
        if rest.strip() == args:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(int(pid), 9)


@POSIX
async def test_timeout_kills_the_process_tree(tmp_path):
    ctx, bash = tool_ctx(tmp_path), Bash()
    started = tmp_path / "started"
    t0 = time.monotonic()
    r = await bash.run(BashInput(command=f"(sleep 30.731 & touch {started}; wait)", timeout=0.6), ctx)
    assert time.monotonic() - t0 < 5
    assert r.is_error and "timed out" in r.content
    assert started.exists()
    await asyncio.sleep(0.2)
    assert not _running("sleep 30.731")


@POSIX
async def test_cancellation_kills_the_process(tmp_path):
    ctx, bash = tool_ctx(tmp_path), Bash()
    task = asyncio.create_task(bash.run(BashInput(command="sleep 30.732"), ctx))
    for _ in range(100):
        if _running("sleep 30.732"):
            break
        await asyncio.sleep(0.05)
    assert _running("sleep 30.732")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert not _running("sleep 30.732")


@POSIX
async def test_large_output_is_spilled_to_disk(tmp_path):
    ctx, bash = tool_ctx(tmp_path), Bash()
    r = await bash.run(BashInput(command="python3 -c \"print('x' * 200000)\""), ctx)
    assert "bytes of output omitted" in r.content
    log = next((tmp_path / ".rein" / "outputs").glob("bash-*.log"))
    assert log.stat().st_size > 200_000
    assert len(r.content) < 40_000


@POSIX
async def test_stdin_is_closed(tmp_path):
    ctx, bash = tool_ctx(tmp_path), Bash()
    r = await bash.run(BashInput(command="read x; echo got:$x", timeout=5), ctx)
    assert "got:" in r.content  # returns immediately instead of hanging on input


async def test_bash_does_not_see_provider_keys(make_runtime: Any, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak-1234567890")
    monkeypatch.setenv("UNRELATED_SETTING", "visible")
    _rt = await make_runtime([])
    ctx = runtime_ctx(_rt)
    res = await Bash().run(
        BashInput(command="echo key=${OPENAI_API_KEY:-unset} other=$UNRELATED_SETTING"), ctx
    )
    assert "key=unset" in res.content and "other=visible" in res.content
    ctx.settings = Settings.model_validate({"shell": {"scrub_env": False}})
    res = await Bash().run(BashInput(command="echo key=${OPENAI_API_KEY:-unset}"), ctx)
    assert "sk-must-not-leak" in res.content  # opt-out works


@POSIX
async def test_cwd_survives_explicit_exit_and_keeps_the_status(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    ctx = tool_ctx(tmp_path)
    r = await Bash().run(BashInput(command="cd sub && exit 3"), ctx)
    assert "Exit code: 3" in r.content
    assert ctx.cwd == (tmp_path / "sub").resolve()
    r = await Bash().run(BashInput(command="cd .. && echo done \\"), ctx)  # trailing backslash
    assert "done" in r.content and ctx.cwd == tmp_path.resolve()


def test_wrap_command_records_cwd_in_a_trap() -> None:
    script = wrap_command("echo hi", r"C:\Temp\rein-cwd-1")
    assert "trap __rein_exit EXIT" in script and "C:/Temp/rein-cwd-1" in script
    assert script.rstrip().endswith("echo hi")


def test_git_bash_is_found_and_wsl_launcher_is_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import rein.tools.shell as shell

    bash = tmp_path / "Git" / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_text("")
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)

    def fake_which(name: str, **kw: Any) -> str | None:
        return r"C:\Windows\System32\bash.exe" if name == "bash" else None

    monkeypatch.setattr(shell, "which", fake_which)
    assert shell._git_bash() is None  # the WSL launcher runs another system: never used
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    assert shell._git_bash() == str(bash)
    assert find_bash(str(bash)) == str(bash)  # shell.shell wins


async def test_missing_bash_is_a_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import rein.tools.shell as shell

    monkeypatch.setattr(shell, "find_bash", lambda configured=None, root=None: None)
    r = await Bash().run(BashInput(command="ls"), tool_ctx(tmp_path))
    assert r.is_error and "Git for Windows" in r.content


@POSIX
async def test_background_children_die_with_the_command(tmp_path: Path) -> None:
    import time as _time

    t0 = _time.monotonic()
    r = await Bash().run(BashInput(command="sleep 300.741 & echo started", timeout=1), tool_ctx(tmp_path))
    # Without a sandbox the child holds the output open until the deadline kills the group; in one, the
    # command's end takes its PID namespace, and every child, with it at once.
    assert _time.monotonic() - t0 < 10 and ("timed out" in r.content or sandbox.detect()[0] is not None)
    await asyncio.sleep(0.3)
    assert not _running("sleep 300.741"), "background child survived"
    t0 = _time.monotonic()
    r = await Bash().run(BashInput(command="exec >/dev/null 2>&1; sleep 8", timeout=1), tool_ctx(tmp_path))
    assert "timed out" in r.content and _time.monotonic() - t0 < 6  # closed output doesn't lift the deadline


def test_which_skips_relative_path_entries_and_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein.procutil import which

    proj, bindir = tmp_path / "proj", tmp_path / "bin"
    exe = "tool.cmd" if os.name == "nt" else "tool"  # (Windows runs only names with a PATHEXT extension)
    for d in (proj, bindir):
        d.mkdir()
        tool = d / exe
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
    monkeypatch.chdir(proj)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", str(proj), str(bindir)]))
    found = which("tool", exclude=[proj])  # (Windows file names are case-insensitive: tool.CMD is tool.cmd)
    assert found is not None and os.path.normcase(found) == os.path.normcase(str(bindir / exe))


@POSIX
def test_the_bash_tool_never_runs_zsh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rein.tools import shell

    zsh = tmp_path / "bin" / "zsh"
    zsh.parent.mkdir()
    zsh.write_text("#!/bin/sh\n")
    zsh.chmod(0o755)
    monkeypatch.setenv("SHELL", str(zsh))
    found = shell._default_shell()
    assert Path(found).name in ("bash", "sh") and found != str(zsh)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "README.md").write_text("x\n")
    configured = tool_ctx(root, Settings(shell={"shell": str(zsh)}))  # named explicitly: allowed, but...
    assert Bash().permission(BashInput(command="cat README.md"), configured).decision is Decision.ASK
    assert Bash().permission(BashInput(command="cat README.md"), tool_ctx(root)).decision is Decision.ALLOW


def test_a_character_cut_by_a_limit_doesnt_hand_utf8_to_a_code_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(textio, "legacy_encodings", lambda: ["cp1252"])
    line = "Größe überschritten, Lösung für Äpfel – café\n"
    f = tmp_path / "notes.md"
    for pad in range(4):
        f.write_bytes(b"x" * pad + (line * 4000).encode())
        d = textio.read_text(f, limit=96_000)
        assert d.encoding == "utf-8" and "Ã" not in d.text, pad
    head = ("ü" * 20).encode()[:-1]  # cut inside its last character
    tail = ("ü" * 20).encode()[1:]  # starts inside its first
    assert textio.output_codec(head, tail, cut=True) == "utf-8"
    assert textio.output_codec(head) == "cp1252"  # what happened without the allowance


@POSIX
async def test_long_utf8_output_keeps_its_encoding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(textio, "legacy_encodings", lambda: ["cp1252"])
    # Lines of 50 two-byte characters and a newline (101 bytes): with no padding the cut after the first
    # 24,000 bytes, and the one before the last 12,000, both fall inside a character.
    for pad in range(2):
        cmd = f"printf '{'x' * pad}'; for i in $(seq 1 2000); do echo '{'ü' * 50}'; done"
        r = await Bash().run(BashInput(command=cmd), tool_ctx(tmp_path))
        assert "bytes of output omitted" in r.content and "Ã" not in r.content, pad
        assert "üüüü" in r.content.split("bytes of output omitted")[0], pad


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    return not stat.exists() or stat.read_text().split()[2] != "Z"


@POSIX
async def test_a_second_interrupt_still_kills_the_whole_group(tmp_path: Path) -> None:
    cmd = "sh -c 'trap \"\" TERM; sleep 300.742' & trap '' TERM; wait"
    task = asyncio.create_task(Bash().run(BashInput(command=cmd, timeout=60), tool_ctx(tmp_path)))
    for _ in range(100):
        if _running("sleep 300.742"):
            break
        await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.3)
    task.cancel()  # a second Ctrl+C while the first one waits for the group to exit
    with pytest.raises(asyncio.CancelledError):
        await task
    try:
        for _ in range(40):
            if not _running("sleep 300.742"):
                break
            await asyncio.sleep(0.05)
        assert not _running("sleep 300.742")
    finally:  # a regression must not leave the sleep behind
        _kill_running("sleep 300.742")


@POSIX
async def test_an_unwritable_output_log_doesnt_stop_the_command(tmp_path: Path) -> None:
    (tmp_path / ".rein").write_text("not a directory\n")  # where the full log would go
    marker = tmp_path / "finished"
    r = await Bash().run(BashInput(command=f"seq 1 20000; touch {marker}; echo done"), tool_ctx(tmp_path))
    assert marker.exists() and not r.is_error
    assert "couldn't be saved" in r.content and r.content.rstrip().endswith("done")


@POSIX
async def test_script_file_mode_runs_the_command_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows passes the script through a file (Git Bash's command-line parser would turn \\\\ into \\)."""
    from rein.tools import shell

    monkeypatch.setattr(shell, "SCRIPT_FILE", True)
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    (tmp_path / "sub").mkdir()
    ctx = tool_ctx(tmp_path)
    r = await Bash().run(BashInput(command="printf '%s\\n' 'a\\\\b' && cd sub && exit 3"), ctx)
    assert "a\\\\b" in r.content and "Exit code: 3" in r.content
    assert ctx.cwd == (tmp_path / "sub").resolve() and list(temp.iterdir()) == []


@POSIX
def test_bash_is_never_taken_from_the_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rein.tools.shell import find_bash

    root = tmp_path / "proj"
    (root / "bin").mkdir(parents=True)
    planted = root / "bin" / "bash"
    planted.write_text("#!/bin/sh\n")
    planted.chmod(0o755)
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setenv(
        "PATH", f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}"
    )  # e.g. direnv's PATH_add bin
    found = find_bash(None, root)
    assert found is not None and not Path(found).resolve().is_relative_to(root.resolve())
    monkeypatch.setenv("SHELL", str(planted))  # $SHELL pointing into the project doesn't count either
    found = find_bash(None, root)
    assert found is not None and not Path(found).resolve().is_relative_to(root.resolve())


@pytest.mark.skipif(os.name == "nt", reason="printenv in Git Bash differs; covered by the helper test")
async def test_read_only_command_gets_no_credentials_approved_one_keeps_them(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rein.tools.shell import find_bash

    if find_bash(None, project) is None:
        pytest.skip("bash not available")
    monkeypatch.setenv("GH_TOKEN", "ghs_secretvalue")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-xyz")
    s = Settings()
    eng = PermissionEngine(s, project, persist=False)
    ctx = tool_ctx(project, s, engine=eng)
    from rein.core.permissions import PermissionCheck

    real = Bash.permission
    # No command that prints the environment is classified read-only; pretend this one were (a
    # classifier gap is exactly what the scrub is for).
    monkeypatch.setattr(
        Bash,
        "permission",
        lambda self, a, c: (
            PermissionCheck(Decision.ALLOW, read_only=True) if a.command == "printenv" else real(self, a, c)
        ),
    )
    ro = BashInput(command="printenv")
    out = (await Bash().run(ro, ctx)).content
    assert "ghs_secretvalue" not in str(out) and "sk-ant-xyz" not in str(out) and "PATH=" in str(out)
    # a command the user approves (not read-only) may need the token (`gh pr create`): kept,
    # while the harness's own provider key is still scrubbed
    rw = BashInput(command="printenv > /dev/null; printenv GH_TOKEN; printenv ANTHROPIC_API_KEY; true")
    out2 = str((await Bash().run(rw, ctx)).content)
    assert "ghs_secretvalue" in out2 and "sk-ant-xyz" not in out2


@POSIX
async def test_read_only_commands_run_git_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A command that runs without approval gets git settings that keep it local: no transport (whatever
    the repository's config says), no lazy fetch, no LFS download, no credential prompt. An approved
    command runs with the user's own settings."""
    from rein.tools import shell

    seen: list[dict[str, str]] = []
    real = asyncio.create_subprocess_exec

    async def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("env") or {})
        return await real(*args, **kwargs)

    monkeypatch.setattr(shell.asyncio, "create_subprocess_exec", spy)
    ctx = tool_ctx(tmp_path)
    await Bash().run(BashInput(command="ls"), ctx)
    await Bash().run(BashInput(command="touch made"), ctx)
    env, approved = seen
    pairs = {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert env["GIT_ALLOW_PROTOCOL"] == ""  # (protocol.file.allow=always in a config can't undo it)
    assert env["GIT_NO_LAZY_FETCH"] == "1"
    assert env["GIT_LFS_SKIP_SMUDGE"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"
    assert pairs["protocol.allow"] == "never" and pairs["credential.helper"] == ""
    assert "GIT_NO_LAZY_FETCH" not in approved and "GIT_LFS_SKIP_SMUDGE" not in approved
