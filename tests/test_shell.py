import asyncio
import os
import time
from pathlib import Path

import pytest

from rein.config import Settings
from rein.core.permissions import PermissionEngine
from rein.core.session import Session
from rein.tools.base import FileTracker, Services, ToolContext
from rein.tools.shell import Bash, BashInput, is_read_only, split_command, suggest_rule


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


pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell semantics")


@pytest.mark.parametrize(
    ("cmd", "read_only"),
    [
        ("ls -la", True),
        ("git status && git diff --stat", True),
        ("cat a | grep b | wc -l", True),
        ("ls 2>/dev/null", True),
        ("pytest -q 2>&1 | tail -3", False),
        ("git diff --output=patch.txt", False),
        ("sed -i s/a/b/ f", False),
        ("echo x >> log", False),
        ("find . -name '*.pyc' -delete", False),
        ("git branch -D old", False),
        ("git branch --show-current", True),
        ("FOO=1 ls", False),
        ("python --version", False),  # version managers and `pytest -h` can run repository code: asks
    ],
)
def test_read_only_classification(cmd, read_only, tmp_path):
    parts = split_command(cmd)
    assert parts is not None  # (judged from an empty directory: the checkout's own .git is no fixture)
    assert all(is_read_only(p, None, tmp_path) for p in parts) is read_only


def test_complex_commands_are_not_split():
    assert split_command("echo $(rm -rf /)") is None
    assert split_command("cat <<EOF\nx\nEOF") is None


def test_suggestions():
    assert suggest_rule(["npm", "run", "lint"]) == "bash(npm run:*)"
    assert suggest_rule(["make", "test", "2", ">&", "1"]) == "bash(make test:*)"
    assert suggest_rule(["./build.sh"]) == "bash(build.sh:*)"


def _ctx(tmp_path: Path, settings: Settings | None = None) -> ToolContext:
    s = settings or Settings()
    return ToolContext(
        root=tmp_path,
        settings=s,
        session=Session("s", str(tmp_path), "m", 0.0),
        files=FileTracker(),
        services=Services(),
        permissions=PermissionEngine(s, tmp_path, persist=False),
        tool_use_id="toolu_x1",
    )


async def test_output_exit_code_and_cwd_persistence(tmp_path):
    (tmp_path / "sub").mkdir()
    ctx, bash = _ctx(tmp_path), Bash()
    r = await bash.run(BashInput(command="echo hello; echo err >&2; exit 3"), ctx)
    assert "hello" in r.content and "err" in r.content and "Exit code: 3" in r.content
    r = await bash.run(BashInput(command="cd sub && pwd"), ctx)
    assert ctx.cwd == (tmp_path / "sub").resolve()
    r = await bash.run(BashInput(command="pwd"), ctx)
    assert str(tmp_path / "sub") in r.content


async def test_timeout_kills_the_process_tree(tmp_path):
    ctx, bash = _ctx(tmp_path), Bash()
    pidfile = tmp_path / "pid"
    t0 = time.monotonic()
    r = await bash.run(BashInput(command=f"(sleep 30 & echo $! > {pidfile}; wait)", timeout=0.6), ctx)
    assert time.monotonic() - t0 < 5
    assert r.is_error and "timed out" in r.content
    pid = int(pidfile.read_text())
    await asyncio.sleep(0.2)
    assert _dead(pid)


async def test_cancellation_kills_the_process(tmp_path):
    ctx, bash = _ctx(tmp_path), Bash()
    pidfile = tmp_path / "pid"
    task = asyncio.create_task(bash.run(BashInput(command=f"echo $$ > {pidfile}; sleep 30"), ctx))
    for _ in range(50):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pid = int(pidfile.read_text())
    await asyncio.sleep(0.2)
    assert _dead(pid)


async def test_large_output_is_spilled_to_disk(tmp_path):
    ctx, bash = _ctx(tmp_path), Bash()
    r = await bash.run(BashInput(command="python3 -c \"print('x' * 200000)\""), ctx)
    assert "bytes of output omitted" in r.content
    log = next((tmp_path / ".rein" / "outputs").glob("bash-*.log"))
    assert log.stat().st_size > 200_000
    assert len(r.content) < 40_000


async def test_stdin_is_closed(tmp_path):
    ctx, bash = _ctx(tmp_path), Bash()
    r = await bash.run(BashInput(command="read x; echo got:$x", timeout=5), ctx)
    assert "got:" in r.content  # returns immediately instead of hanging on input
