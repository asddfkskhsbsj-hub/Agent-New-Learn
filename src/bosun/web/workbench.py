"""Several projects in one ``bosun web``: a controller (and runtime) per folder, one shown at a time.

The open tabs follow the active project. A turn running in another project keeps running there;
its approvals wait until you switch back (the project list shows it as busy). Changing a project's
pack or trust rebuilds its runtime, which needs the project idle: a pack shapes the system prompt and
the tools, which are fixed for the life of a chat.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from bosun import projects, trust
from bosun.config import ConfigError
from bosun.paths import find_project_root
from bosun.runtime import Runtime
from bosun.web.controller import Busy, Tab, WebController

log = logging.getLogger(__name__)

# factory(folder) builds a runtime for a folder; factory(folder, pack="none") one without its pack
RuntimeFactory = Callable[..., Awaitable[Runtime]]


def _key(path: Path | str) -> str:
    return str(Path(path).expanduser().resolve())


class Workbench:
    def __init__(self, first: WebController, factory: RuntimeFactory | None = None) -> None:
        self.factory = factory
        self.active = first
        self.controllers: dict[str, WebController] = {_key(first.rt.root): first}
        self.owned: list[Runtime] = []  # runtimes this workbench created (the first one is the caller's)
        self._lock = asyncio.Lock()  # opening, removing and rebuilding projects happen one at a time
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
        folder = Path(path).expanduser()
        if not folder.is_absolute() or not folder.is_dir():
            projects.register(folder)  # raises the ValueError that says why
        # A sub-folder of a repository is that repository's project (bosun's root search), so the key, the
        # registry entry and the runtime all name the same folder.
        key = _key(find_project_root(folder.resolve()))
        async with self._lock:  # two quick opens of one folder must not build two runtimes
            target = self.controllers.get(key)
            projects.register(key)  # marks it opened
            if target is None:
                rt = await factory(Path(key))
                self.owned.append(rt)
                target = WebController(rt)
                target.bench = self
                self.controllers[key] = target
            self._show(target)

    async def remove(self, path: str) -> None:
        self._need_factory()
        key = _key(path)
        async with self._lock:
            if key == _key(self.active.rt.root):
                raise ValueError("switch to another project before removing this one")
            c = self.controllers.get(key)
            if c is not None and c.busy:
                raise Busy("a turn is running in that project")
            if not projects.remove(key):
                raise KeyError("not a registered project")
            if c is not None:  # forgotten: its runtime (and MCP servers) stop now, not at exit
                del self.controllers[key]
                await self._close(c)
            self.active.push_state()

    def rename(self, path: str, name: str) -> None:
        self._need_factory()
        projects.update(path, name=name)
        self.active.push_state()

    async def set_pack(self, name: str | None) -> None:
        """Your pack choice for the active project ("none": no pack); new chats use it.

        The choice is saved only once a runtime with it has been built, so a failure changes nothing."""
        factory = self._need_factory()
        async with self._lock:
            self.active._idle()
            from bosun.packs import resolve_pack

            root = self.active.rt.root
            if name not in (None, "none"):
                resolve_pack(name, root, trusted=trust.is_trusted(root))  # ValueError if unknown or malformed
            before = projects.register(root).pack
            projects.update(root, pack=name)
            try:
                await self._rebuild(factory)
            except BaseException:
                projects.update(root, pack=before)
                raise

    async def set_trust(self, trusted: bool) -> None:
        """Grant or revoke trust in the active project, and rebuild its runtime to match.

        Revoking fails closed: the trusted runtime (the project's config, hooks and MCP servers) never
        outlives the revocation. If the project can't be rebuilt as it is (say its chosen pack lived in
        the project's own ``.bosun/packs``), it is rebuilt with no pack, and failing that, shut down."""
        factory = self._need_factory()
        async with self._lock:
            self.active._idle()
            root = self.active.rt.root
            trust.trust(root, trusted=trusted)
            try:
                await self._rebuild(factory)
            except Exception as e:
                if trusted:
                    trust.trust(root, trusted=False)  # granting failed: back to where it was
                    raise
                log.warning("rebuilding %s after revoking trust failed (%s); using no pack", root, e)
                try:
                    await self._rebuild(factory, pack="none")
                except Exception:
                    await self._close(self.active)  # nothing trusted keeps running
                    raise
                raise ConfigError(
                    f"Trust revoked. The project's pack could not be loaded without trust ({e}), so this "
                    "folder now runs with no pack; choose one in Plugins."
                ) from e

    async def _rebuild(self, factory: RuntimeFactory, **kw: Any) -> None:
        old = self.active
        key = _key(old.rt.root)
        rt = await factory(Path(key), **kw)  # may raise (a now-invalid config): the old one stays in place
        self.owned.append(rt)
        fresh = WebController(rt)
        fresh.bench = self
        for k, c in list(self.controllers.items()):  # every key that pointed at the old one
            if c is old:
                self.controllers[k] = fresh
        self.controllers[key] = fresh
        self._show(fresh)
        await self._close(old)

    async def _close(self, c: WebController) -> None:
        with contextlib.suppress(Exception):
            await c.aclose()
        if c.rt in self.owned:
            self.owned.remove(c.rt)
            with contextlib.suppress(Exception):
                await c.rt.aclose()

    async def aclose(self) -> None:
        for c in list(self.controllers.values()):
            with contextlib.suppress(Exception):
                await c.aclose()
        for rt in self.owned:
            with contextlib.suppress(Exception):
                await rt.aclose()
