"""Filesystem locations.

* ``REIN_HOME`` (default ``~/.rein``) holds user-level state: config, the state
  database (sessions, long-term memory, usage), logs and prompt history.
* A *project* is the nearest ancestor of the working directory that contains
  ``.git`` or ``.rein``. Its ``.rein/`` directory holds project config, the
  knowledge index and spilled tool outputs.
"""

from __future__ import annotations

import os
from pathlib import Path


def rein_home() -> Path:
    home = Path(os.environ.get("REIN_HOME", Path.home() / ".rein")).expanduser()
    home.mkdir(parents=True, exist_ok=True)
    return home


def find_project_root(start: Path | None = None) -> Path:
    """Nearest ancestor with ``.git`` or ``.rein`` (never REIN_HOME itself)."""
    start = (start or Path.cwd()).resolve()
    home_state = rein_home().resolve()
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
        marker = d / ".rein"
        if marker.is_dir() and marker.resolve() != home_state:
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


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def display_path(path: Path, root: Path) -> str:
    """Short, human-friendly path: relative to the project, else ~-abbreviated."""
    p = path.resolve()
    try:
        return str(p.relative_to(root.resolve())) or "."
    except ValueError:
        try:
            return "~/" + str(p.relative_to(Path.home()))
        except ValueError:
            return str(p)
