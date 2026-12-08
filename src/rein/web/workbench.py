"""Several projects in one ``rein web``: a controller (and runtime) per folder, one shown at a time.

The open tabs follow the active project. A turn running in another project keeps running there;
its approvals wait until you switch back (the project list shows it as busy). Changing a project's
pack or trust rebuilds its runtime, which needs the project idle: a pack shapes the system prompt and
the tools, which are fixed for the life of a chat.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from rein import projects, trust
from rein.runtime import Runtime
from rein.web.controller import Busy, Tab, WebController

log = logging.getLogger(__name__)

RuntimeFactory = Callable[[Path], Awaitable[Runtime]]


def _key(path: Path | str) -> str:
    return str(Path(path).expanduser().resolve())


class Workbench:
    def __init__(self, first: WebController, factory: RuntimeFactory | None = None) -> None:
        self.factory = factory
        self.active = first
        self.controllers: dict[str, WebController] = {_key(first.rt.root): first}
        self.owned: list[Runtime] = []  # runtimes this workbench created (the first one is the caller's)
        first.bench = self
        if factory is not None:
            with contextlib.suppress(OSError, ValueError):
                projects.register(first.rt.root)

    # ------------------------------------------------------------------ tabs

    def connect(self) -> Tab:
        return self.active.connect()

    def disconnect(self, tab: Tab) -> None:
        for c in self.controllers.values():
            c.disconnect(tab)

    def _show(self, target: WebController) -> None:
        if target is self.active:
            for tab in list(target.tabs):
                tab.send(target.hello())
            return
        tabs, self.active.tabs = self.active.tabs, set()
        self.active = target
        target.tabs |= tabs
        for tab in list(target.tabs):
            tab.send(target.hello())

    # ------------------------------------------------------------------ projects

    def projects_state(self) -> list[dict[str, Any]]:
        listed = projects.load() if self.factory is not None else []
        active = _key(self.active.rt.root)
        if not any(p.path == active for p in listed):
            listed.insert(0, projects.Project(active, Path(active).name or active))
        out = []
        for p in listed:
            c = self.controllers.get(p.path)
            running = c.rt.pack.spec.name if c is not None and c.rt.pack is not None else None
            out.append(
                {
                    "path": p.path,
                    "name": p.name,
                    "pack": p.pack,
                    "running_pack": running if c is not None else p.pack,
                    "active": p.path == active,
                    "open": c is not None,
                    "busy": bool(c and c.busy),
                    "exists": Path(p.path).is_dir(),
                }
            )
        return out

    def _need_factory(self) -> RuntimeFactory:
        if self.factory is None:
            raise ValueError("this server serves one project only")
        return self.factory

    async def open(self, path: str) -> None:
        factory = self._need_factory()
        key = _key(path)
        target = self.controllers.get(key)
        if target is None:
            projects.register(key)  # ValueError for anything but an existing folder
            rt = await factory(Path(key))
            self.owned.append(rt)
            target = WebController(rt)
            target.bench = self
            self.controllers[key] = target
        else:
            projects.register(key)  # marks it opened
        self._show(target)

    def remove(self, path: str) -> None:
        self._need_factory()
        key = _key(path)
        if key == _key(self.active.rt.root):
            raise ValueError("switch to another project before removing this one")
        c = self.controllers.get(key)
        if c is not None and c.busy:
            raise Busy("a turn is running in that project")
        if not projects.remove(key):
            raise KeyError("not a registered project")
        self.active.push_state()

    def rename(self, path: str, name: str) -> None:
        self._need_factory()
        projects.update(path, name=name)
        self.active.push_state()

    async def set_pack(self, name: str | None) -> None:
        """Your pack choice for the active project ("none": no pack); new chats use it."""
        factory = self._need_factory()
        self.active._idle()
        from rein.packs import resolve_pack

        root = self.active.rt.root
        if name not in (None, "none"):
            resolve_pack(name, root, trusted=trust.is_trusted(root))  # ValueError if unknown or malformed
        projects.register(root)
        projects.update(root, pack=name)
        await self._rebuild(factory)

    async def set_trust(self, trusted: bool) -> None:
        factory = self._need_factory()
        self.active._idle()
        trust.trust(self.active.rt.root, trusted=trusted)
        await self._rebuild(factory)

    async def _rebuild(self, factory: RuntimeFactory) -> None:
        old = self.active
        key = _key(old.rt.root)
        rt = await factory(Path(key))  # may raise (a now-invalid config): the old one stays in place
        self.owned.append(rt)
        fresh = WebController(rt)
        fresh.bench = self
        self.controllers[key] = fresh
        self._show(fresh)
        await old.aclose()
        if old.rt in self.owned:
            self.owned.remove(old.rt)
            with contextlib.suppress(Exception):
                await old.rt.aclose()

    async def aclose(self) -> None:
        for c in list(self.controllers.values()):
            with contextlib.suppress(Exception):
                await c.aclose()
        for rt in self.owned:
            with contextlib.suppress(Exception):
                await rt.aclose()
