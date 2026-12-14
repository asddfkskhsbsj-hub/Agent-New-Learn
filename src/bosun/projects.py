"""Projects: the folders you work in with bosun, and your choices for each.

A project is a folder on this machine; its chats, memories, knowledge base and audit trail are keyed by
the folder. The registry (``~/.bosun/projects.json``) lists the folders ``bosun web`` can switch between,
with a display name and the domain pack you chose. It lives in your home directory, not in the folder:
a repository can't add itself or change your choice of pack.

Several bosun processes may share the file, so every change is a read-modify-write under a lock file,
and a file that doesn't parse is set aside (``projects.json.bad-<time>``) rather than overwritten.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bosun.paths import bosun_home

log = logging.getLogger(__name__)
_lock = threading.Lock()
_UNSET: object = object()
LOCK_WAIT = 5.0  # seconds to wait for another process's write
LOCK_STALE = 30.0  # a lock file older than this was left by a crashed process


@dataclass
class Project:
    path: str
    name: str
    pack: str | None = None  # None: no choice made here (config or default applies); "none": no pack
    added: float = 0.0
    opened: float = 0.0


def registry_file() -> Path:
    return bosun_home() / "projects.json"


def _key(path: Path | str) -> str:
    return str(Path(path).expanduser().resolve())


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _parse(raw: Any) -> list[Project]:
    out: list[Project] = []
    for item in raw.get("projects", []) if isinstance(raw, dict) else []:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            out.append(
                Project(
                    path=item["path"],
                    name=str(item.get("name") or Path(item["path"]).name),
                    pack=item.get("pack") if isinstance(item.get("pack"), str) else None,
                    added=_num(item.get("added")),
                    opened=_num(item.get("opened")),
                )
            )
    return out


def _read() -> tuple[list[Project], bool]:
    """The registry, and whether the file (if any) could be read as one."""
    f = registry_file()
    try:
        text = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], True
    except OSError:
        return [], False
    try:
        raw = json.loads(text)
    except ValueError:
        return [], False
    return _parse(raw), isinstance(raw, dict)


def load() -> list[Project]:
    return _read()[0]


@contextlib.contextmanager
def _locked() -> Iterator[list[Project]]:
    """The registry for a change: this thread and other bosun processes wait their turn."""
    f = registry_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    lock = f.with_name(".projects.lock")
    with _lock:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                break
            except FileExistsError:
                with contextlib.suppress(OSError):
                    if time.time() - lock.stat().st_mtime > LOCK_STALE:
                        lock.unlink()
                        continue
                if time.monotonic() > deadline:
                    raise OSError("another bosun is updating the project list; try again") from None
                time.sleep(0.05)
        try:
            projects, ok = _read()
            if not ok and f.exists():  # keep what can't be read instead of overwriting it
                backup = f.with_name(f"projects.json.bad-{int(time.time())}")
                with contextlib.suppress(OSError):
                    f.replace(backup)
                    log.warning("%s could not be read; moved it to %s", f, backup)
            yield projects
        finally:
            with contextlib.suppress(OSError):
                lock.unlink()


def _save(projects: list[Project]) -> None:
    f = registry_file()
    tmp = f.with_name(f".projects.{os.getpid()}.{threading.get_ident()}.tmp")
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
    with _locked() as projects:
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
    with _locked() as projects:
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
    with _locked() as projects:
        kept = [p for p in projects if p.path != key]
        if len(kept) == len(projects):
            return False
        _save(kept)
        return True
