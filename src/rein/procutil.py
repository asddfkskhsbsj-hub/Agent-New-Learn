"""Child processes that can be stopped as a whole tree, on POSIX and on Windows.

POSIX: the child starts a new session (its own process group), and the group gets SIGTERM, then
SIGKILL. Windows has no process groups in that sense: the child starts in a new process group (so it
gets no console Ctrl+C meant for rein), and ``taskkill /T`` ends it together with everything it
started. Killing only the shell would leave its children running (a hung test runner, a dev server).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
from typing import Any


def group_kwargs() -> dict[str, Any]:
    """Keyword arguments for ``asyncio.create_subprocess_*`` that make the child killable as a tree."""
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)}
    return {"start_new_session": True}


async def kill_tree(proc: asyncio.subprocess.Process, *, grace: float = 2.0) -> None:
    """Stop ``proc`` and its descendants: politely first (POSIX), then for good."""
    if proc.returncode is not None:
        return
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        await _taskkill(proc.pid)
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.kill()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM if grace > 0 else signal.SIGKILL)
        if grace > 0:
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace)
                return
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=5)


async def _taskkill(pid: int) -> None:  # pragma: no cover - Windows only
    with contextlib.suppress(Exception):
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/F",
            "/T",
            "/PID",
            str(pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(killer.wait(), timeout=10)
