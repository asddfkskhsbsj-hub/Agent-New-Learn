"""Filesystem locations.

* ``REIN_HOME`` (default ``~/.rein``) holds user-level state: config, the state
  database (sessions, long-term memory, usage), logs and prompt history.
* A *project* is the nearest ancestor of the working directory that contains
  ``.git`` or ``.rein``. Its ``.rein/`` directory holds project config, the
  knowledge index and spilled tool outputs.
"""

from __future__ import annotations

import os
import re
from pathlib import Path


def rein_home() -> Path:
    home = Path(os.environ.get("REIN_HOME", Path.home() / ".rein")).expanduser()
    home.mkdir(parents=True, exist_ok=True)
    return home


def find_project_root(start: Path | None = None) -> Path:
    """Nearest ancestor with ``.git`` or ``.rein``. rein's own state folder is no marker: neither REIN_HOME
    nor the default ``~/.rein`` (left behind when REIN_HOME points elsewhere), which would make the
    home folder the project of everything under it that has no repository of its own."""
    start = (start or Path.cwd()).resolve()
    state_dirs = {rein_home().resolve(), (Path.home() / ".rein").resolve()}
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
        marker = d / ".rein"
        if marker.is_dir() and marker.resolve() not in state_dirs:
            return d
    return start


def project_state_dir(root: Path) -> Path:
    d = root / ".rein"
    d.mkdir(parents=True, exist_ok=True)
    gi = d / ".gitignore"
    if not gi.exists():
        # Machine-written state stays out of version control; config.toml,
        # commands/ and mcp.json are meant to be committed.
        gi.write_text("knowledge.db*\noutputs/\nconfig.local.toml\npermissions.local.json\n")
    return d


def logs_dir() -> Path:
    d = rein_home() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_db_path() -> Path:
    return rein_home() / "state.db"


def outputs_dir(root: Path) -> Path:
    d = project_state_dir(root) / "outputs"
    d.mkdir(parents=True, exist_ok=True)
    return d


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
