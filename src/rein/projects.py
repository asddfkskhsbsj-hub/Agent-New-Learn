"""Projects: the folders you work in with rein, and your choices for each.

A project is a folder on this machine; its chats, memories, knowledge base and audit trail are keyed by
the folder. The registry (``~/.rein/projects.json``) lists the folders ``rein web`` can switch between,
with a display name and the domain pack you chose. It lives in your home directory, not in the folder:
a repository can't add itself or change your choice of pack.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from rein.paths import rein_home

_lock = threading.Lock()
_UNSET: object = object()


@dataclass
class Project:
    path: str
    name: str
    pack: str | None = None  # None: no choice made here (config or default applies); "none": no pack
    added: float = 0.0
    opened: float = 0.0


def registry_file() -> Path:
    return rein_home() / "projects.json"


def _key(path: Path | str) -> str:
    return str(Path(path).expanduser().resolve())


def load() -> list[Project]:
    f = registry_file()
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out: list[Project] = []
    for item in raw.get("projects", []) if isinstance(raw, dict) else []:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            out.append(
                Project(
                    path=item["path"],
                    name=str(item.get("name") or Path(item["path"]).name),
                    pack=item.get("pack") if isinstance(item.get("pack"), str) else None,
                    added=float(item.get("added") or 0),
                    opened=float(item.get("opened") or 0),
                )
            )
    return out


def _save(projects: list[Project]) -> None:
    f = registry_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f".projects.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"projects": [asdict(p) for p in projects]}, indent=2) + "\n", encoding="utf-8")
    tmp.replace(f)


def get(path: Path | str) -> Project | None:
    key = _key(path)
    return next((p for p in load() if p.path == key), None)


def register(path: Path | str, name: str | None = None) -> Project:
    """Add a folder (idempotent); marks it opened now. Raises ValueError for anything but a directory."""
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ValueError("give the folder's full path")
    if not p.is_dir():
        raise ValueError(f"{p} is not a folder")
    key = _key(p)
    with _lock:
        projects = load()
        found = next((x for x in projects if x.path == key), None)
        now = time.time()
        if found is None:
            found = Project(key, (name or Path(key).name or key).strip()[:80], added=now)
            projects.append(found)
        elif name:
            found.name = name.strip()[:80]
        found.opened = now
        _save(projects)
        return found


def update(path: Path | str, *, name: str | None = None, pack: str | object | None = _UNSET) -> Project:
    """Rename, or set the pack (None: no choice; "none": no pack). Raises KeyError if unregistered."""
    key = _key(path)
    with _lock:
        projects = load()
        found = next((x for x in projects if x.path == key), None)
        if found is None:
            raise KeyError(f"{key} is not a registered project")
        if name is not None:
            if not name.strip():
                raise ValueError("a project needs a name")
            found.name = name.strip()[:80]
        if pack is not _UNSET:
            found.pack = pack if isinstance(pack, str) else None
        _save(projects)
        return found


def remove(path: Path | str) -> bool:
    """Forget a folder (its chats and files are untouched)."""
    key = _key(path)
    with _lock:
        projects = load()
        kept = [p for p in projects if p.path != key]
        if len(kept) == len(projects):
            return False
        _save(kept)
        return True
