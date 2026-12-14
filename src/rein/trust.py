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
  (rein writes it there itself; it is git-ignored, so one that comes with a repository was put there);
* ``.rein/packs/<name>/pack.toml``: a project's own domain pack, with its permission rules (commands
  allowed without asking) and ``log_dirs`` (folders read without asking).

A cloned repository could use any of them to run code or send your API key elsewhere, so they take
effect only in projects you trust: the terminal UI asks once per project, and ``rein trust`` records
it for headless runs. Trust pins the files' contents: when one of them changes afterwards (a pull, a
branch switch), the project is untrusted again until you confirm. In an untrusted project "don't ask again" also lasts for the session only (a
saved grant would be indistinguishable from one the repository shipped). User-level files
(``~/.rein/...``) are always trusted. Instructions (``AGENTS.md``) and prompt templates
(``.rein/commands/``) are text the model reads and are loaded regardless; they can't run anything by
themselves, and a project's command never replaces a user command of the same name.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Literal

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


# Files whose content is pinned when a project is trusted. A later change to any of them (a `git pull`
# that adds an MCP server or a hook, a new .env, a checked-out branch with other permission rules)
# withdraws trust until the user confirms again. rein's own writes (saved grants) re-pin.
# .rein/knowledge.db is left out: rein rewrites it on every index and it is git-ignored.
FINGERPRINTED = tuple(f for f in PROJECT_FILES if f != ".rein/knowledge.db")


def _pack_manifests(root: Path) -> list[str]:
    """The project's own packs' manifests (``.rein/packs/<name>/pack.toml``), in a fixed order. Their
    instructions, prompts and runbooks are text the model reads, like AGENTS.md; the manifest holds what
    acts without asking (allow rules, log_dirs)."""
    base = root / ".rein" / "packs"
    try:
        names = sorted(d.name for d in base.iterdir() if (d / "pack.toml").is_file())
    except OSError:
        return []
    return [f".rein/packs/{n}/pack.toml" for n in names]


def _store() -> Path:
    return rein_home() / "trusted.json"


def _key(root: Path) -> str:
    return os.path.normcase(str(root.resolve()))


def fingerprint(root: Path) -> str:
    """SHA-256 over the trust-sensitive files that exist (names and contents)."""
    h = hashlib.sha256(b"rein-trust-v2\0")
    for name in (*FINGERPRINTED, *_pack_manifests(root)):
        f = root / name
        try:
            data = f.read_bytes() if f.is_file() else None
        except OSError:
            data = b"\0unreadable"
        if data is not None:
            h.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return h.hexdigest()


def _load() -> dict[str, str | None]:
    """Trusted project keys and their pinned fingerprints (None: an entry from before pinning)."""
    try:
        data = json.loads(_store().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    projects = data.get("projects", {}) if isinstance(data, dict) else {}
    if isinstance(projects, list):  # the original format: paths only
        return {str(p): None for p in projects if isinstance(p, str)}
    if not isinstance(projects, dict):
        return {}
    return {str(k): (v if isinstance(v, str) else None) for k, v in projects.items()}


def _save(projects: dict[str, str | None]) -> None:
    store = _store()
    store.parent.mkdir(parents=True, exist_ok=True)
    tmp = store.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 2, "projects": projects}, indent=2) + "\n", encoding="utf-8")
    tmp.replace(store)


def trust_state(root: Path) -> Literal["trusted", "changed", "legacy", "untrusted"]:
    """``changed``: trusted once, but its configuration files differ from what was trusted.
    ``legacy``: trusted by a rein that recorded only the path; what the files were then is unknown, so
    the current ones are not taken as trusted until the user confirms them once (``rein trust``)."""
    key = _key(root)
    if key == _key(Path.home()):
        return "trusted"  # the home directory itself: its files are the user's own configuration
    projects = _load()
    if key not in projects:
        return "untrusted"
    pinned = projects[key]
    if pinned is None:
        return "legacy"
    return "trusted" if pinned == fingerprint(root) else "changed"


def is_trusted(root: Path) -> bool:
    """Whether the project's own configuration files take effect (trusted, and unchanged since)."""
    return trust_state(root) == "trusted"


real_is_trusted = is_trusted  # (the test suite replaces is_trusted; this keeps the real one at hand)


def trust(root: Path, trusted: bool = True) -> None:
    """Record (or, with ``trusted=False``, withdraw) trust in a project, pinning its current files."""
    key = _key(root)
    projects = {k: v for k, v in _load().items() if k != key}
    if trusted:
        projects[key] = fingerprint(root)
    _save(projects)


def repin(root: Path) -> None:
    """After rein itself changed a trust-sensitive file of a project that was trusted until then."""
    key = _key(root)
    projects = _load()
    if key in projects:
        projects[key] = fingerprint(root)
        _save(projects)


def project_files(root: Path) -> list[Path]:
    """The project's configuration files that need trust (those that exist)."""
    return [root / f for f in PROJECT_FILES if (root / f).is_file()] + [
        root / f for f in _pack_manifests(root)
    ]


def untrusted_files(root: Path) -> list[Path]:
    """Configuration files rein is ignoring because the project isn't trusted (or changed since)."""
    return [] if is_trusted(root) else project_files(root)
