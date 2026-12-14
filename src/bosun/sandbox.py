"""An OS sandbox around the commands the agent runs (``[sandbox]`` in ~/.bosun/config.toml).

Approval decides *whether* a command runs; the sandbox limits *what it can reach* once it does, so a
command you approved without reading every flag, or one a prompt injection talked the model into, can't
go further than the project. Inside the sandbox a command:

* writes only the writable roots: the project, ``permissions.additional_dirs``, ``sandbox.writable``
  and a private temporary directory (Linux: an empty ``/tmp`` per call);
* can't change what makes bosun or git run code inside those roots: the git directory's hooks and
  configuration (submodules' too), ``.bosun/``, ``.mcp.json``, ``.env`` and ``.envrc`` stay read-only,
  and so do your home directory's dot-files when the project contains your home;
* can't read bosun's home (API keys, sessions) or the usual credential stores (``~/.ssh``, ``~/.aws``,
  ``~/.config/gcloud``, ``~/.kube``, ``~/.docker``, ``~/.netrc``, ...) or anything in ``sandbox.hidden``;
* has no network unless ``sandbox.network`` is set, and (Linux) can't connect to the Unix sockets
  under ``/run`` (docker, D-Bus, the per-user runtime directory) nor see other processes.

Backends: Linux uses bubblewrap (``bwrap``: mount, PID, IPC and network namespaces); macOS uses
``sandbox-exec`` with a generated Seatbelt profile. Windows has none. Each is probed once per process
(a binary can be installed and still unusable, e.g. without unprivileged user namespaces).

This is containment for one user's commands, not a boundary for hostile code you'd run unattended:
the kernel is shared, the project itself is writable, and what the command prints reaches the model.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from bosun.netproxy import BRIDGE, BRIDGE_PORT
from bosun.paths import bosun_home, expand_user
from bosun.procutil import which

if TYPE_CHECKING:
    from bosun.config import Settings

Backend = Literal["bwrap", "seatbelt"]

# Under the home directory: where credentials conventionally live.
CREDENTIAL_STORES = (
    ".ssh",
    ".aws",
    ".azure",
    ".config/gcloud",
    ".config/gh",
    ".config/hub",
    ".config/op",
    ".kube",
    ".docker",
    ".gnupg",
    ".password-store",
    ".local/share/keyrings",
    ".terraform.d",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".pgpass",
    ".my.cnf",
    ".git-credentials",
    ".vault-token",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".gem/credentials",
    "Library/Keychains",
)

# Inside a writable root: files that make bosun (trusted projects) or a shell run code or change policy.
PROTECTED_FILES = (".bosun", ".mcp.json", ".env", ".envrc")

_SOCKET_DIRS = ("/run", "/var/run")
_SOCKET_SCAN_LIMIT = 4000  # entries looked at under /run before giving up on finding more sockets
_SOCKET_SCAN_DEPTH = 4
_SEATBELT = "/usr/bin/sandbox-exec"


@dataclass(frozen=True, slots=True)
class Policy:
    """What a sandboxed command may touch. Paths are resolved."""

    writable: tuple[Path, ...]
    protected: tuple[Path, ...]  # read-only although inside a writable root
    hidden: tuple[Path, ...]  # neither readable nor writable
    network: bool
    sockets: tuple[Path, ...] = ()  # Unix sockets to mask (Linux; with no network)
    # Directories between a writable root and a protected path (``.git`` for ``.git/hooks``), shallowest
    # first: they may not be renamed or removed, or a command could move the protected path aside and
    # put a writable one in its place.
    pinned: tuple[Path, ...] = ()
    allowed_hosts: tuple[str, ...] = ()  # with no network: hosts reachable through bosun's proxy

    @property
    def proxied(self) -> bool:
        return not self.network and bool(self.allowed_hosts)


@dataclass(frozen=True, slots=True)
class Status:
    mode: Literal["off", "on", "required"]
    backend: Backend | None  # what this platform offers, when it works
    detail: str  # the binary in use, or why there is none
    network: bool = False
    auto_allow: bool = False
    allowed_hosts: tuple[str, ...] = ()

    @property
    def active(self) -> bool:
        """Commands run in the sandbox."""
        return self.mode != "off" and self.backend is not None

    @property
    def broken(self) -> bool:
        """The sandbox was asked for and isn't available."""
        return self.mode != "off" and self.backend is None

    @property
    def auto_allows(self) -> bool:
        """Commands that would ask run without asking (only with the network off)."""
        return self.active and self.auto_allow and not self.network

    def describe(self) -> str:
        if self.mode == "off":
            return "off"
        if self.backend is None:
            what = "every command is refused" if self.mode == "required" else "commands run unsandboxed"
            return f"unavailable ({self.detail}): {what}"
        net = (
            "network on"
            if self.network
            else f"network: {len(self.allowed_hosts)} host{'s' if len(self.allowed_hosts) != 1 else ''}"
            if self.allowed_hosts
            else "no network"
        )
        parts: list[str] = [self.backend, net]
        if self.auto_allows:
            parts.append("commands run without asking")
        if self.mode == "required":
            parts.append("required")
        return " · ".join(parts)


def status(settings: Settings, exclude: Iterable[Path] = ()) -> Status:
    """The sandbox as configured and as this machine can provide it. ``exclude``: directories a
    ``bwrap`` binary must not come from (the project)."""
    cfg = settings.sandbox
    if cfg.mode == "off":
        return Status("off", None, "", cfg.network, cfg.auto_allow, tuple(cfg.allowed_hosts))
    backend, detail = find_backend(tuple(p.resolve() for p in exclude))
    return Status(cfg.mode, backend, detail, cfg.network, cfg.auto_allow, tuple(cfg.allowed_hosts))


def find_backend(exclude: tuple[Path, ...] = ()) -> tuple[Backend | None, str]:
    """(backend, the binary) when one works here, else (None, why not)."""
    if sys.platform.startswith("linux"):
        binary = which("bwrap", exclude=exclude)
        if binary is None:
            return None, "bubblewrap (bwrap) is not installed"
        why = _probe(("bwrap", binary))
        return ("bwrap", binary) if why is None else (None, why)
    if sys.platform == "darwin":
        if not os.path.isfile(_SEATBELT):
            return None, f"{_SEATBELT} is missing"
        why = _probe(("seatbelt", _SEATBELT))
        return ("seatbelt", _SEATBELT) if why is None else (None, why)
    return None, f"no sandbox on {sys.platform}"


@cache
def _probe(which_one: tuple[str, str]) -> str | None:
    """Run a trivial command in the sandbox: None when it works, else why not (cached per binary)."""
    kind, binary = which_one
    if kind == "bwrap":
        argv = [binary, "--die-with-parent", "--unshare-all", "--ro-bind", "/", "/", "--dev", "/dev"]
        argv += ["--proc", "/proc", "--tmpfs", "/tmp", "--", "/bin/sh", "-c", ":"]
    else:
        argv = [binary, "-p", "(version 1)(allow default)(deny network*)", "/usr/bin/true"]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return f"{binary} failed to start: {e}"
    if done.returncode == 0:
        return None
    msg = done.stderr.decode("utf-8", "replace").strip().splitlines()
    first = msg[0][:200] if msg else f"exit {done.returncode}"
    hint = (
        " (unprivileged user namespaces are off: see docs/GUIDE.md#the-sandbox)"
        if kind == "bwrap"
        and ("namespace" in first or "uid map" in first or "Operation not permitted" in first)
        else ""
    )
    return f"{binary} doesn't work here: {first}{hint}"


# ---------------------------------------------------------------------------------------------- policy


def policy(settings: Settings, root: Path, *, backend: Backend) -> Policy:
    """The policy for a command in project ``root`` under ``settings``."""
    cfg = settings.sandbox
    home = _real(Path.home())
    writable = _unique([_real(root), *_paths([*settings.permissions.additional_dirs, *cfg.writable], root)])
    exists_only = backend == "bwrap"  # a bind mount needs a path; a Seatbelt rule covers creating one
    if exists_only:
        writable = [w for w in writable if w.is_dir()]
    protected: list[Path] = []
    for w in writable:
        protected += _protected_in(w, writable, exists_only)
    if any(_inside(home, w) for w in writable):  # the project is (or contains) your home directory
        try:
            protected += [home / p.name for p in home.iterdir() if p.name.startswith(".")]
        except OSError:
            pass
    hidden = [bosun_home(), *(home / c for c in CREDENTIAL_STORES), *_paths(cfg.hidden, root)]
    if backend == "bwrap":
        if xdg := os.environ.get("XDG_RUNTIME_DIR"):
            hidden.append(Path(xdg))
        hidden.append(Path("/run/user"))
    resolved: list[Path] = []
    for h in hidden:
        r = _real(h)
        if exists_only and not os.path.lexists(r):
            continue
        if any(_inside(w, r) for w in writable):  # hiding it would hide the project (or a writable root)
            continue
        resolved.append(r)
    resolved = _unique(resolved)
    protected = [p for p in _unique(_real(p) for p in protected) if not any(_inside(p, h) for h in resolved)]
    sockets = _sockets(resolved) if backend == "bwrap" else ()
    pinned = _pinned(protected, writable, exists_only)
    return Policy(
        tuple(writable),
        tuple(protected),
        tuple(resolved),
        cfg.network,
        tuple(sockets),
        tuple(pinned),
        tuple(cfg.allowed_hosts),
    )


def _pinned(protected: list[Path], writable: list[Path], exists_only: bool) -> list[Path]:
    out: list[Path] = []
    for p in protected:
        roots = [w for w in writable if _inside(p, w)]
        if not roots:
            continue
        root = max(roots, key=lambda w: len(w.parts))
        out += [a for a in p.parents if a != root and _inside(a, root)]
    found = _unique(out)
    if exists_only:
        found = [d for d in found if d.is_dir() and not d.is_symlink()]
    return sorted(found, key=lambda d: len(d.parts))


def _real(p: Path) -> Path:
    """``p`` with symlinks resolved; its absolute path when that fails (a symlink loop: Python 3.11's
    resolve raises on one, and /run/udev holds some)."""
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(p))


def _inside(p: Path, root: Path) -> bool:
    """``p`` is ``root`` or below it (both already real: no filesystem access)."""
    return p == root or root in p.parents


def _paths(raw: Iterable[str], root: Path) -> list[Path]:
    out = []
    for r in raw:
        p = expand_user(r)
        if p is None:
            continue
        out.append(_real(p if p.is_absolute() else root / p))
    return out


def _unique(paths: Iterable[Path]) -> list[Path]:
    seen: dict[Path, None] = {}
    for p in paths:
        seen.setdefault(p, None)
    return list(seen)


def _protected_in(w: Path, writable: list[Path], exists_only: bool) -> list[Path]:
    """What stays read-only in writable root ``w``: bosun's and the shell's project files, and the git
    directory's hooks and configuration (submodules' and worktrees' too) when it lies in a writable root."""
    from bosun.tools import gitcheck  # (the exact rules git uses to find its directory)

    out = [w / f for f in PROTECTED_FILES]
    try:
        gitdir = gitcheck._gitdir_of(w)
        if gitdir is not None:
            common = _real(gitcheck._common_dir(gitdir))
            gitdir = _real(gitdir)
            dirs = _unique([gitdir, common])
            try:
                dirs += gitcheck._modules(common)
            except (gitcheck.Unsafe, OSError, RuntimeError):
                out.append(common / "modules")  # can't list them safely: none of them is writable
            for d in dirs:
                out += [d / "hooks", d / "config", d / "config.worktree"]
    except (gitcheck.Unsafe, OSError, RuntimeError):
        out.append(w / ".git")  # git's view of it is unclear: all of it stays read-only
    out = [p for p in out if any(_inside(p, x) for x in writable)]  # (elsewhere it's read-only anyway)
    return [p for p in out if os.path.lexists(p)] if exists_only else out


def _sockets(hidden: list[Path]) -> list[Path]:
    """Unix sockets under /run and /var/run (docker, containerd, D-Bus, ...): a socket on a read-only
    mount still accepts connections, and a network namespace doesn't cover them."""
    found: list[Path] = []
    seen = 0
    for top in _SOCKET_DIRS:
        if os.path.islink(top) or not os.path.isdir(top):
            continue
        todo: list[tuple[str, int]] = [(top, 0)]
        while todo and seen < _SOCKET_SCAN_LIMIT:
            d, depth = todo.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for e in entries:
                seen += 1
                p = Path(e.path)
                if any(_inside(p, h) for h in hidden):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISSOCK(st.st_mode):
                    found.append(p)
                elif stat.S_ISDIR(st.st_mode) and depth < _SOCKET_SCAN_DEPTH:
                    todo.append((e.path, depth + 1))
    return found


# ---------------------------------------------------------------------------------------------- wrapping


@dataclass(slots=True)
class Wrapped:
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)  # variables to set for the command


def wrap(
    backend: Backend,
    binary: str,
    pol: Policy,
    inner: list[str],
    *,
    cwd: Path,
    scratch: Path,
    proxy: Path | int | None = None,
) -> Wrapped:
    """``inner`` (the shell and its script) run in the sandbox. ``scratch``: a directory bosun made for
    this call that the command must be able to write (where it records its final working directory).
    ``proxy``: where bosun's filtering proxy listens (bosun.netproxy): a Unix socket in ``scratch`` (bwrap,
    reached through a bridge inside the sandbox) or a loopback port (Seatbelt allows only that one)."""
    if backend == "bwrap":
        extra: list[Path] = []
        if isinstance(proxy, Path):
            # The bridge needs only the standard library (-I): run the real interpreter, not a venv's link to
            # it; one installed under /tmp (which the sandbox replaces) is bound in read-only.
            interp = Path(os.path.realpath(sys.executable))
            if _inside(interp, Path("/tmp")):
                extra.append(Path(os.path.realpath(sys.base_prefix)))
            inner = [str(interp), "-I", "-c", BRIDGE, str(proxy), str(BRIDGE_PORT), "--", *inner]
        argv = bwrap_argv(binary, pol, inner, cwd=cwd, scratch=scratch, read_only=extra)
        return Wrapped(argv, {"TMPDIR": "/tmp"})
    port = proxy if isinstance(proxy, int) else None
    profile, params = seatbelt_profile(pol, temp_dirs=_mac_temp_dirs(scratch), proxy_port=port)
    argv = [binary, "-p", profile]
    for k, v in params.items():
        argv += ["-D", f"{k}={v}"]
    return Wrapped([*argv, "--", *inner])


def bwrap_argv(
    binary: str, pol: Policy, inner: list[str], *, cwd: Path, scratch: Path, read_only: Iterable[Path] = ()
) -> list[str]:
    a = [binary, "--die-with-parent", "--unshare-all"]
    if pol.network:
        a.append("--share-net")
    # Later mounts cover earlier ones: the whole system read-only, then the writable roots, then what
    # stays read-only inside them, then what is hidden.
    a += ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for r in read_only:  # (what bosun itself needs from under /tmp)
        a += ["--ro-bind", str(r), str(r)]
    for w in pol.writable:
        a += ["--bind", str(w), str(w)]
    s = str(scratch.resolve())
    a += ["--bind", s, s]
    for d in pol.pinned:  # a mount point can't be renamed or removed (EBUSY)
        a += ["--bind", str(d), str(d)]
    for p in pol.protected:
        a += ["--ro-bind", str(p), str(p)]
    for h in pol.hidden:
        a += ["--tmpfs", str(h)] if h.is_dir() else ["--ro-bind", "/dev/null", str(h)]
    for sock in pol.sockets:
        a += ["--ro-bind", "/dev/null", str(sock)]
    a += ["--chdir", str(cwd), "--", *inner]
    return a


def seatbelt_profile(
    pol: Policy, *, temp_dirs: Iterable[Path] = (), proxy_port: int | None = None
) -> tuple[str, dict[str, str]]:
    """A Seatbelt (SBPL) profile and its parameters. Paths are passed as parameters, never spliced into
    the profile's text, so no path can change its syntax. Later rules take precedence."""
    params: dict[str, str] = {}

    def sub(p: Path) -> str:
        return f'(subpath (param "{_param(params, p)}"))'

    writable = " ".join(sub(p) for p in [*pol.writable, *temp_dirs])
    devices = '(literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") (literal "/dev/dtracehelper")'
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        f'(allow file-write* {writable} {devices} (regex #"^/dev/fd/"))',
    ]
    if pol.protected:
        lines.append(f"(deny file-write* {' '.join(sub(p) for p in pol.protected)})")
    if pol.pinned:  # the directory itself (renaming, removing it), not what is created inside it
        lit = " ".join(f'(literal (param "{_param(params, d)}"))' for d in pol.pinned)
        lines.append(f"(deny file-write* {lit})")
    if pol.hidden:
        lines.append(f"(deny file-read* file-write* {' '.join(sub(p) for p in pol.hidden)})")
    if pol.network:
        lines.append('(deny network-outbound (literal "/private/var/run/docker.sock"))')
    else:
        lines.append("(deny network*)")
        if proxy_port is not None:  # bosun's filtering proxy, and nothing else (an int: no syntax to inject)
            lines.append(f'(allow network-outbound (remote ip "localhost:{int(proxy_port)}"))')
    return "\n".join(lines) + "\n", params


def _param(params: dict[str, str], p: Path) -> str:
    name = f"P{len(params)}"
    params[name] = str(p)
    return name


def _mac_temp_dirs(scratch: Path) -> list[Path]:
    """The per-user temporary and cache directories (``$TMPDIR`` and its siblings), /private/tmp and
    the call's scratch directory."""
    tmp = Path(tempfile.gettempdir()).resolve()
    dirs = [Path("/private/tmp"), Path("/private/var/tmp"), scratch.resolve()]
    if str(tmp).startswith("/private/var/folders/"):
        dirs.append(tmp.parent)  # T (temporary) and C (caches: clang's module cache, ...)
    else:
        dirs.append(tmp)
    return _unique(dirs)


# ---------------------------------------------------------------------------------------------- messages

FAILED_NOTE = (
    "[This command ran in the sandbox: {limits}. If it failed for that reason (a download, a write "
    "outside the project, a credential it needed), {again}, which asks the user.]"
)


def limits(pol_network: bool, allowed_hosts: Iterable[str] = ()) -> str:
    hosts = list(allowed_hosts)
    net = (
        "network allowed"
        if pol_network
        else f"network only to {', '.join(hosts)} (through HTTPS_PROXY)"
        if hosts
        else "no network"
    )
    return f"{net}, writes only inside the project and temporary files, no access to credentials"
