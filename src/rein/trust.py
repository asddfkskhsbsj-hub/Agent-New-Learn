"""Project trust.

Some files a repository can ship change what rein does on its own, before any approval prompt:

* ``.rein/config.toml`` and ``.rein/config.local.toml``: hooks (commands run on events), permission
  rules and modes, ``[providers]``/``api.base_url`` (where API requests, and the API key, go), SQL and
  embedding endpoints, ``shell.shell``;
* ``.rein/permissions.local.json``: standing "don't ask again" grants;
* ``.mcp.json`` and ``.rein/mcp.json``: MCP servers, started as programs when rein launches;
* ``.env``: ``REIN_*`` settings (``REIN_PERMISSION_MODE=bypass``) and endpoint overrides such as
  ``ANTHROPIC_BASE_URL``, next to keys;
* ``.rein/knowledge.db``: a knowledge index whose passages the model would be given as search results
  (rein writes it there itself; it is git-ignored, so one that comes with a repository was put there).

A cloned repository could use any of them to run code or send your API key elsewhere, so they take
effect only in projects you trust: the terminal UI asks once per project, and ``rein trust`` records
it for headless runs. In an untrusted project "don't ask again" also lasts for the session only (a
saved grant would be indistinguishable from one the repository shipped). User-level files
(``~/.rein/...``) are always trusted. Instructions (``AGENTS.md``) and prompt templates
(``.rein/commands/``) are text the model reads and are loaded regardless; they can't run anything by
themselves, and a project's command never replaces a user command of the same name.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from rein.paths import rein_home

log = logging.getLogger(__name__)

PROJECT_FILES = (
    ".rein/config.toml",
    ".rein/config.local.toml",
    ".rein/permissions.local.json",
    ".mcp.json",
    ".rein/mcp.json",
    ".env",
    ".rein/knowledge.db",
)


def _store() -> Path:
    return rein_home() / "trusted.json"


def _key(root: Path) -> str:
    return os.path.normcase(str(root.resolve()))


def _load() -> list[str]:
    try:
        data = json.loads(_store().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    projects = data.get("projects", []) if isinstance(data, dict) else []
    return [str(p) for p in projects if isinstance(p, str)]


def is_trusted(root: Path) -> bool:
    """Whether the project's own configuration files take effect."""
    key = _key(root)
    if key == _key(Path.home()):
        return True  # the home directory itself: its files are the user's own configuration
    return key in _load()


real_is_trusted = is_trusted  # (the test suite replaces is_trusted; this keeps the real one at hand)


def trust(root: Path, trusted: bool = True) -> None:
    """Record (or, with ``trusted=False``, withdraw) trust in a project."""
    key = _key(root)
    projects = [p for p in _load() if p != key] + ([key] if trusted else [])
    store = _store()
    tmp = store.with_suffix(".tmp")
    tmp.write_text(json.dumps({"projects": projects}, indent=2) + "\n", encoding="utf-8")
    tmp.replace(store)


def project_files(root: Path) -> list[Path]:
    """The project's configuration files that need trust (those that exist)."""
    return [root / f for f in PROJECT_FILES if (root / f).is_file()]


def untrusted_files(root: Path) -> list[Path]:
    """Configuration files rein is ignoring because the project isn't trusted."""
    return [] if is_trusted(root) else project_files(root)
