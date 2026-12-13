"""The OS sandbox for the commands the agent runs (the bash tool, and run_checks through it).

The permission system decides whether a command runs; this limits what a running command can do, so a
command that was misjudged (a classifier gap, an approval given too quickly, a prompt-injected script)
still can't write outside the project or, when auto-approved as read-only, reach the network or your
credentials. Backends: bubblewrap (``bwrap``) on Linux, ``sandbox-exec`` on macOS; Windows has none.

Policy, by what the command is:

* **read-only** (auto-approved by the classifier): the filesystem is read-only except the temporary
  folder; no network; credential files and folders (``~/.ssh``, ``~/.aws``, ... and rein's own home) are
  hidden. Such a command needs none of that, so if the classifier is wrong about one, it can do nothing.
* **approved** (by you, or a rule you wrote): writes only inside the project, the extra workspace folders
  (``permissions.additional_dirs``), the temporary folder and ``shell.sandbox_writable`` (by default the
  usual package caches); the network is reachable; your credentials stay readable (``git push`` needs your
  ssh key), except rein's own keys file. With ``shell.sandbox = "strict"`` it gets the read-only policy's
  hidden credentials too, and the network only with ``shell.sandbox_network``.

Either way a command sees the machine's processes (``ps``, ``lsof`` and ``top`` are how a host is
diagnosed), but not the environment or memory of rein and the shells it was started from, where API keys
you exported live (bubblewrap). Under ``strict`` it gets a PID namespace and sees no other process at all.

``shell.sandbox``: ``auto`` (the default) uses a sandbox when this machine has one and runs commands
without one otherwise (``rein doctor`` and the web UI's Environment say which); ``strict`` refuses to run a
command without one; ``off`` never uses one. A project's own config can make this stricter, never weaker
(rein.config). This module only builds the command line: it runs nothing but the one-time probe.
"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from rein.paths import expand_user, rein_home

# Files and folders under your home that hold credentials (hidden from read-only commands, and from every
# command under "strict"). Missing ones are skipped.
CREDENTIALS = (
    ".ssh",
    ".aws",
    ".azure",
    ".gnupg",
    ".kube",
    ".docker",
    ".config/gcloud",
    ".config/gh",
    ".netrc",
    ".git-credentials",
    ".pypirc",
    ".npmrc",
)
DEFAULT_WRITABLE = ("~/.cache", "~/.npm", "~/.cargo", "~/.rustup", "~/go", "~/.gradle", "~/.m2")
MODES = ("off", "auto", "strict")


class SandboxUnavailable(Exception):
    """``strict`` was asked for and this machine has no working sandbox; the message says why."""


@dataclass(frozen=True)
class Policy:
    writable: tuple[Path, ...]  # folders the command may write (everything else is read-only)
    hidden: tuple[Path, ...]  # files and folders it can't see at all
    network: bool
    # "strict": a PID namespace of its own (it sees no other process). Otherwise it sees them (ps, lsof and
    # top are how a host is diagnosed) except the memory and environment of `guarded` (rein and the shells
    # it was started from, where API keys you exported live).
    own_pids: bool = False
    guarded: tuple[int, ...] = ()


@dataclass(frozen=True)
class Backend:
    name: str  # "bubblewrap" | "sandbox-exec"
    exe: str


@functools.cache
def detect() -> tuple[Backend | None, str]:
    """This machine's sandbox, and a sentence for the person when there is none. Probed once: bubblewrap
    is installed on many machines where user namespaces are switched off, so it is run, not just found."""
    if sys.platform.startswith("linux"):
        exe = shutil.which("bwrap")
        if exe is None:
            return None, "bubblewrap (bwrap) is not installed: install it (apt/dnf/pacman: bubblewrap)"
        try:
            probe = subprocess.run(
                [exe, "--ro-bind", "/", "/", "--unshare-pid", "--dev", "/dev", "--proc", "/proc", "true"],
                capture_output=True,
                timeout=10,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return None, f"bubblewrap could not run: {e}"
        if probe.returncode != 0:
            why = probe.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no reason given"]
            return None, f"bubblewrap is installed but can't create a sandbox here ({why[0]})"
        return Backend("bubblewrap", exe), ""
    if sys.platform == "darwin":
        exe = shutil.which("sandbox-exec") or (
            "/usr/bin/sandbox-exec" if Path("/usr/bin/sandbox-exec").exists() else None
        )
        return (Backend("sandbox-exec", exe), "") if exe else (None, "sandbox-exec is missing")
    return None, "no OS sandbox on this platform: run rein in a container or VM for untrusted work"


def _real(paths: Iterable[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        try:
            r = p.resolve()
        except (OSError, RuntimeError):
            continue
        if r.exists() and r not in out:
            out.append(r)
    return out


def _within(p: Path, base: Path) -> bool:
    return p == base or base in p.parents


def policy(
    *,
    root: Path,
    read_only: bool,
    strict: bool,
    extra_dirs: Sequence[Path] = (),
    writable: Sequence[str] = DEFAULT_WRITABLE,
    network: bool = True,
    home: Path | None = None,
) -> Policy:
    """What a command may do (see the module's docstring). ``extra_dirs``: the workspace's other folders;
    ``writable``: ``shell.sandbox_writable``; ``network``: ``shell.sandbox_network``."""
    home = home or Path.home()
    temp = [Path(tempfile.gettempdir())]
    keys = rein_home() / ".env"
    credentials = [home / c for c in CREDENTIALS]
    if read_only:
        allowed = _real(temp)
        hidden = _real([*credentials, rein_home()])
        net = False
    else:
        extra = [d for d in (expand_user(w) for w in writable) if d is not None]  # (an unknown ~user: none)
        allowed = _real([root, *extra_dirs, *temp, *extra])
        hidden = _real([*credentials, rein_home()] if strict else [keys])
        net = network or not strict
    # Never hide what the command works in (a project under ~/.docker, say): it would see an empty folder.
    hidden = [h for h in hidden if not any(_within(a, h) for a in [root.resolve(), *allowed])]
    return Policy(tuple(allowed), tuple(hidden), net, own_pids=strict, guarded=() if strict else _lineage())


def _lineage() -> tuple[int, ...]:
    """This process and its ancestors (Linux: from /proc), the ones whose environment can hold your keys."""
    out: list[int] = []
    pid = os.getpid()
    while pid > 1 and len(out) < 64:
        out.append(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            break
        pid = int(stat.rsplit(")", 1)[1].split()[1])  # (the name in parentheses may hold spaces)
    return tuple(out)


def wrap(argv: Sequence[str], backend: Backend, p: Policy) -> list[str]:
    """``argv`` run inside the sandbox ``p`` describes."""
    if backend.name == "bubblewrap":
        return [backend.exe, *_bwrap_args(p), "--", *argv]
    return [backend.exe, "-p", sbpl(p), *argv]


def _bwrap_args(p: Policy) -> list[str]:
    # Later mounts cover earlier ones: the read-only root (with the host's /proc), then the writable folders,
    # then what is hidden. --die-with-parent: a killed rein leaves nothing running. The process group
    # survives the wrapper, so a timeout still kills the whole tree.
    args = ["--die-with-parent", "--unshare-ipc", "--ro-bind", "/", "/", "--dev", "/dev"]
    if p.own_pids:
        args += ["--unshare-pid", "--proc", "/proc"]
    if not p.network:
        args.append("--unshare-net")
    for w in p.writable:
        args += ["--bind", str(w), str(w)]
    for h in p.hidden:
        args += ["--tmpfs", str(h)] if h.is_dir() else ["--ro-bind", "/dev/null", str(h)]
    for pid in () if p.own_pids else p.guarded:
        for part in ("environ", "mem"):
            if Path(f"/proc/{pid}/{part}").exists():
                args += ["--ro-bind", "/dev/null", f"/proc/{pid}/{part}"]
    return args


def _q(path: Path) -> str:
    # (a macOS profile: POSIX paths, also when it is built elsewhere, as in the tests on Windows)
    return '"' + path.as_posix().replace("\\", "\\\\").replace('"', '\\"') + '"'


def sbpl(p: Policy) -> str:
    """The macOS sandbox profile for ``p``: everything allowed, then writes denied except the writable
    folders and the devices a shell needs, reads of hidden paths denied, and the network when it is off.
    In SBPL the last matching rule wins."""
    lines = ["(version 1)", "(allow default)", "(deny file-write*)"]
    targets = " ".join(f"(subpath {_q(w)})" for w in p.writable)
    lines.append(
        f'(allow file-write* {targets} (literal "/dev/null") (literal "/dev/zero") (regex #"^/dev/fd/") '
        '(regex #"^/dev/tty"))'
    )
    if p.hidden:
        lines.append("(deny file-read* " + " ".join(f"(subpath {_q(h)})" for h in p.hidden) + ")")
    if not p.network:
        lines.append("(deny network*)")
    return "\n".join(lines)


def describe(mode: str) -> str:
    """One line for ``rein doctor`` and the web UI's Environment: what protects the commands it runs."""
    if mode == "off":
        return 'off (shell.sandbox = "off")'
    backend, why = detect()
    if backend is not None:
        return f"{backend.name} ({mode})"
    return f"none: {why}" + (" (strict: commands are refused)" if mode == "strict" else "")


def for_command(
    argv: Sequence[str],
    *,
    mode: str,
    root: Path,
    read_only: bool,
    extra_dirs: Sequence[Path] = (),
    writable: Sequence[str] = DEFAULT_WRITABLE,
    network: bool = True,
) -> list[str]:
    """``argv`` as it should be run under ``mode``. SandboxUnavailable under ``strict`` without a sandbox."""
    if mode == "off":
        return list(argv)
    backend, why = detect()
    if backend is None:
        if mode == "strict":
            raise SandboxUnavailable(f'shell.sandbox is "strict" and {why}')
        return list(argv)
    p = policy(
        root=root,
        read_only=read_only,
        strict=mode == "strict",
        extra_dirs=extra_dirs,
        writable=writable,
        network=network,
    )
    return wrap(argv, backend, p)


__all__ = [
    "CREDENTIALS",
    "DEFAULT_WRITABLE",
    "MODES",
    "Backend",
    "Policy",
    "SandboxUnavailable",
    "describe",
    "detect",
    "for_command",
    "policy",
    "sbpl",
    "wrap",
]
