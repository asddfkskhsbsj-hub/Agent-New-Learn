"""Child processes that can be stopped as a whole tree, on POSIX and on Windows.

POSIX: the child starts a new session (its own process group), and the group gets SIGTERM, then
SIGKILL. Windows has no process groups in that sense: the child starts in a new process group (so it
gets no console Ctrl+C meant for bosun), and ``taskkill /T`` ends it together with everything it
started. Killing only the shell would leave its children running (a hung test runner, a dev server).
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import os
import re
import signal
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def which(name: str, *, exclude: Iterable[Path] = ()) -> str | None:
    """An executable on PATH, by absolute PATH entries only.

    ``shutil.which`` (and CreateProcess on Windows) look in the current directory first, which is
    usually the project: a repository could ship its own ``rg.exe`` or ``git.exe``. Relative PATH
    entries and directories under ``exclude`` (the project) are skipped for the same reason.
    """
    if os.path.isabs(name):
        return name if os.path.isfile(name) else None
    skip = [e.resolve() for e in exclude]
    exts = [""]
    if os.name == "nt":
        pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
        exts = (
            [""] if any(name.lower().endswith(e.lower()) for e in pathext if e) else [e for e in pathext if e]
        )
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        d = Path(entry)
        try:
            if any(d.resolve().is_relative_to(x) for x in skip):
                continue
        except OSError:
            continue
        for ext in exts:
            cand = d / f"{name}{ext}"
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    return None


def group_kwargs() -> dict[str, Any]:
    """Keyword arguments for ``asyncio.create_subprocess_*`` that make the child killable as a tree."""
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)}
    return {"start_new_session": True}


async def kill_tree(proc: asyncio.subprocess.Process, *, grace: float = 2.0) -> None:
    """Stop ``proc`` and its descendants: politely first (POSIX), then for good.

    On POSIX the whole process group is signalled even when the shell itself has already exited:
    ``sleep 300 &`` (a dev server, a watcher) lives on in the group and must not be left behind.
    On Windows ``taskkill /T`` walks the tree from the shell, so it only reaches children while the
    shell is still running.

    A cancellation that arrives meanwhile (a second Ctrl+C or Esc) can't leave the tree running: it
    ends the grace period at once, and propagates once the processes are gone.
    """
    kill = asyncio.ensure_future(_stop(proc, grace))
    interrupted: asyncio.CancelledError | None = None
    while not kill.done():
        try:
            await asyncio.shield(kill)
        except asyncio.CancelledError as e:
            interrupted = e
            _force(proc)
    if interrupted is not None:
        raise interrupted


def _force(proc: asyncio.subprocess.Process) -> None:
    """Kill without grace (the tree is being stopped already)."""
    if os.name == "nt":  # pragma: no cover - Windows only: taskkill /F is already running
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.kill()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)


async def _stop(proc: asyncio.subprocess.Process, grace: float) -> None:
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        if proc.returncode is None:
            await _taskkill(proc.pid)
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                proc.kill()
    else:
        pgid = proc.pid  # the child started a new session: its pid is the group id
        try:
            os.killpg(pgid, signal.SIGTERM if grace > 0 else signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # the whole group is gone already
        else:
            end = time.monotonic() + grace
            while grace > 0 and time.monotonic() < end:
                if proc.returncode is None:  # reap the leader, or it lingers in the group as a zombie
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(proc.wait(), timeout=0.05)
                try:
                    os.killpg(pgid, 0)
                except (ProcessLookupError, PermissionError):
                    break  # every member has exited
                await asyncio.sleep(0.05)
            else:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=5)


async def _taskkill(pid: int) -> None:  # pragma: no cover - Windows only
    with contextlib.suppress(Exception):
        system32 = Path(os.environ.get("SystemRoot", r"C:\\Windows")) / "System32"
        killer = await asyncio.create_subprocess_exec(
            str(system32 / "taskkill.exe"),  # never a taskkill.exe from the project directory
            "/F",
            "/T",
            "/PID",
            str(pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(killer.wait(), timeout=10)


# Names that conventionally hold credentials: GH_TOKEN, NPM_TOKEN, AWS_SECRET_ACCESS_KEY, DATABASE_PASSWORD,
# OPENAI_API_KEY, ... (and the agent socket that lets `git push`/`ssh` authenticate).
_CREDENTIAL_NAME = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL|_AUTH$)", re.I
)
_CREDENTIAL_EXACT = {"SSH_AUTH_SOCK", "GPG_AGENT_INFO", "KUBECONFIG", "DOCKER_AUTH_CONFIG", "PGPASSFILE"}


def is_credential_name(name: str) -> bool:
    return name.upper() in _CREDENTIAL_EXACT or bool(_CREDENTIAL_NAME.search(name))


def scrub_env(
    env: dict[str, str], names: Iterable[str] = (), patterns: Iterable[str] = (), *, credentials: bool = False
) -> dict[str, str]:
    """Remove ``names``, names matching any fnmatch ``patterns`` and, with ``credentials``, every
    credential-like name (in place; returns ``env``)."""
    drop = set(names)
    pats = [p.upper() for p in patterns]
    for k in list(env):
        ku = k.upper()
        if (
            k in drop
            or ku in drop
            or any(fnmatch.fnmatchcase(ku, p) for p in pats)
            or (credentials and is_credential_name(k))
        ):
            del env[k]
    return env
