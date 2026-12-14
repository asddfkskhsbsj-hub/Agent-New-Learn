"""Filesystem locations.

* ``BOSUN_HOME`` (default ``~/.bosun``) holds user-level state: config, the state
  database (sessions, long-term memory, usage), logs and prompt history.
* A *project* is the nearest ancestor of the working directory that contains
  ``.git`` or ``.bosun``. Its ``.bosun/`` directory holds project config, the
  knowledge index and spilled tool outputs.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
from pathlib import Path


def migrate_legacy_home() -> str | None:
    """Bosun was called rein: move ``~/.rein`` (keys, sessions, memory, trusted projects, settings) to
    ``~/.bosun`` once, before anything creates the new one. Returns what it did, or None. Only the default
    location: with BOSUN_HOME set, that folder is yours to manage."""
    if os.environ.get("BOSUN_HOME"):
        return None
    old, new = Path.home() / ".rein", Path.home() / ".bosun"
    if new.exists() or old.is_symlink() or not old.is_dir():
        return None
    try:
        old.rename(new)
    except OSError as e:
        return f"bosun: could not move {old} to {new} ({e.strerror or e}): move it yourself to keep your settings."
    return f"bosun: moved your settings and history from {old} to {new} (rein is now called Bosun)."


def bosun_home() -> Path:
    """Bosun's own folder: keys, transcripts, memory, the audit trail. Private to you (0700 on POSIX): with
    the usual umask a new folder would let anyone on the machine read every conversation, and a folder that
    is already open to others is closed the next time Bosun starts. Files inside need nothing more, since
    no one else can enter the folder."""
    home = Path(os.environ.get("BOSUN_HOME", Path.home() / ".bosun")).expanduser()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            st = home.stat()
            if st.st_mode & 0o077 and st.st_uid == os.getuid():
                home.chmod(0o700)
    return home


def find_project_root(start: Path | None = None) -> Path:
    """Nearest ancestor with ``.git`` or ``.bosun``. bosun's own state folder is no marker: neither BOSUN_HOME
    nor the default ``~/.bosun`` (left behind when BOSUN_HOME points elsewhere), which would make the
    home folder the project of everything under it that has no repository of its own."""
    start = (start or Path.cwd()).resolve()
    state_dirs = {bosun_home().resolve(), (Path.home() / ".bosun").resolve()}
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
        marker = d / ".bosun"
        if marker.is_dir() and marker.resolve() not in state_dirs:
            return d
    return start


class UnsafePath(OSError):
    """A path bosun writes its state to is a link, or leads out of the project."""


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)  # (POSIX; on Windows the link check before opening stands alone)
_BINARY = getattr(os, "O_BINARY", 0)


def _not_a_link(p: Path) -> None:
    isjunction = getattr(os.path, "isjunction", None)  # Windows junctions (Python 3.12+)
    if p.is_symlink() or (isjunction is not None and isjunction(p)):
        raise UnsafePath(
            f"{p} is a link: bosun writes its state only into real files and folders of the project"
        )


def state_dir(root: Path, *parts: str) -> Path:
    """``root/.bosun[/parts...]``, created as needed. Every component must be a real folder (a repository can
    ship a link at ``.bosun`` or below it), and the result must resolve inside the resolved project root:
    UnsafePath otherwise, and nothing is written."""
    real_root = root.resolve()
    d = root
    for name in (".bosun", *parts):
        d = d / name
        _not_a_link(d)
        d.mkdir(exist_ok=True)
        _not_a_link(d)  # (made by someone else between the check and mkdir)
    if not is_within(d.resolve(), real_root):
        raise UnsafePath(f"{d} leads out of the project")
    return d


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Replace ``path`` with ``data`` through a new temporary file: neither the temporary name nor ``path``
    is followed if it is a link (os.replace replaces a link itself), so a write can't land elsewhere."""
    tmp = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def create_new(path: Path, mode: int = 0o644) -> int:
    """A file descriptor to a file created now at ``path``: it fails if anything (a link included) is there."""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY, mode)


def open_for_write(path: Path, *, append: bool = False, mode: int = 0o644) -> int:
    """A file descriptor to write ``path`` (created if missing), refusing a link at ``path``."""
    _not_a_link(path)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC) | _NOFOLLOW | _BINARY
    return os.open(path, flags, mode)


def project_state_dir(root: Path) -> Path:
    d = state_dir(root)
    gi = d / ".gitignore"
    if not gi.exists() and not gi.is_symlink():
        # Machine-written state stays out of version control; config.toml,
        # commands/ and mcp.json are meant to be committed.
        atomic_write(gi, b"knowledge.db*\noutputs/\nconfig.local.toml\npermissions.local.json\n")
    return d


def logs_dir() -> Path:
    d = bosun_home() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_db_path() -> Path:
    return bosun_home() / "state.db"


def outputs_dir(root: Path) -> Path:
    project_state_dir(root)
    return state_dir(root, "outputs")


def expand_user(raw: str) -> Path | None:
    """``raw`` with a leading ``~`` or ``~user`` expanded; None when it can't be resolved.

    ``Path.expanduser`` raises ``RuntimeError`` for ``~-``, ``~+`` (bash's OLDPWD/PWD) and unknown
    users; callers that vet paths must treat those as "unknown location", never as relative paths.
    """
    if not raw.startswith("~"):
        return Path(raw)
    head = re.split(r"[/\\]", raw, maxsplit=1)[0]
    if head == "~":
        return Path.home() / raw[2:] if len(raw) > 1 else Path.home()
    if not re.fullmatch(r"~[A-Za-z0-9_][A-Za-z0-9_.\-]*", head):
        return None  # ~-, ~+, ~1: directory-stack forms
    expanded = os.path.expanduser(raw)
    return None if expanded.startswith("~") else Path(expanded)


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def display_path(path: Path, root: Path) -> str:
    """Short, human-friendly path: relative to the project, else ~-abbreviated. Always with forward
    slashes: Python, Git Bash and the Windows API all accept them, so the model sees one spelling."""
    p = path.resolve()
    try:
        return p.relative_to(root.resolve()).as_posix()
    except ValueError:
        try:
            return "~/" + p.relative_to(Path.home()).as_posix()
        except ValueError:
            return p.as_posix()
