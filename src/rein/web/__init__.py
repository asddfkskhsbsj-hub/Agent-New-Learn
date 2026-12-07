"""Browser frontend: ``rein web`` serves a local page that drives the same agent as the terminal UI."""

from __future__ import annotations

import asyncio
import sys
import threading
import webbrowser
from collections.abc import Callable
from typing import TextIO

from rein.core.agent import Agent
from rein.core.session import Session
from rein.runtime import Runtime
from rein.web.controller import WebController
from rein.web.server import WebServer


async def serve(
    rt: Runtime,
    session: Session | None = None,
    *,
    port: int = 0,
    open_browser: bool = True,
    on_agent: Callable[[Agent], None] | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """Serve until cancelled (Ctrl+C), then save the session like the terminal UI does on exit.

    ``on_agent`` adjusts the first session's agent before any page sees it (resume flags)."""
    controller = WebController(rt, session)
    if on_agent is not None:
        on_agent(controller.agent)
    server = WebServer(controller, port=port)
    await server.start()
    print(f"rein is running at {server.url}", file=out)
    print("Keep this link private: it controls the agent. Ctrl+C stops the server.", file=out, flush=True)
    if open_browser:  # (a blocking call on some systems: never on the event loop)
        threading.Thread(target=webbrowser.open, args=(server.url,), daemon=True).start()
    rt.prewarm(controller.session.model)
    try:
        await asyncio.Event().wait()
    finally:
        await server.aclose()
        await controller.aclose()
        if rt.memories_pending(controller.session):
            print("Saving memories…", file=out, flush=True)
            await rt.save_memories(controller.session)
        print(f"Session {controller.session.id} saved.", file=out)
    return 0
