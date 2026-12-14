"""Browser frontend: ``bosun web`` serves a local page that drives the same agent as the terminal UI."""

from __future__ import annotations

import asyncio
import sys
import threading
import webbrowser
from collections.abc import Callable
from typing import TextIO

from bosun.core.agent import Agent
from bosun.core.session import Session
from bosun.runtime import Runtime
from bosun.web.controller import WebController
from bosun.web.server import WebServer
from bosun.web.workbench import RuntimeFactory, Workbench


async def serve(
    rt: Runtime,
    session: Session | None = None,
    *,
    port: int = 0,
    open_browser: bool = True,
    on_agent: Callable[[Agent], None] | None = None,
    factory: RuntimeFactory | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """Serve until cancelled (Ctrl+C), then save the session like the terminal UI does on exit.

    ``on_agent`` adjusts the first session's agent before any page sees it (resume flags);
    ``factory`` builds the runtime of another project folder (without it, only ``rt``'s is served)."""
    controller = WebController(rt, session)
    if on_agent is not None:
        on_agent(controller.agent)
    bench = Workbench(controller, factory)
    server = WebServer(bench, port=port)
    await server.start()
    print(f"bosun is running at {server.url}", file=out)
    print("Keep this link private: it controls the agent. Ctrl+C stops the server.", file=out, flush=True)
    if open_browser:  # (a blocking call on some systems: never on the event loop)
        threading.Thread(target=webbrowser.open, args=(server.url,), daemon=True).start()
    rt.prewarm(controller.session.model)
    try:
        await asyncio.Event().wait()
    finally:
        await server.aclose()
        last = bench.active
        for c in bench.controllers.values():
            if c.rt.memories_pending(c.session):
                print(f"Saving memories ({c.rt.root.name})…", file=out, flush=True)
                await c.rt.save_memories(c.session)
        await bench.aclose()
        print(f"Session {last.session.id} saved.", file=out)
    return 0
