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
from rein.web.window import Window, open_window
from rein.web.workbench import RuntimeFactory, Workbench


async def serve(
    rt: Runtime,
    session: Session | None = None,
    *,
    port: int = 0,
    open_browser: bool = True,
    on_agent: Callable[[Agent], None] | None = None,
    factory: RuntimeFactory | None = None,
    out: TextIO = sys.stdout,
    app: bool = False,
) -> int:
    """Serve until cancelled (Ctrl+C), then save the session like the terminal UI does on exit. ``app``: in
    a window of its own (rein.web.window), and only while it is open.

    ``on_agent`` adjusts the first session's agent before any page sees it (resume flags);
    ``factory`` builds the runtime of another project folder (without it, only ``rt``'s is served)."""
    controller = WebController(rt, session)
    if on_agent is not None:
        on_agent(controller.agent)
    bench = Workbench(controller, factory)
    server = WebServer(bench, port=port)
    await server.start()
    if app:  # the window gets a one-time code; the token goes nowhere (a desktop app's output is a log file)
        print(
            f"rein is running on port {server.port}, in its own window. Closing it stops rein.",
            file=out,
            flush=True,
        )
    else:
        print(f"rein is running at {server.url}", file=out)
        print("Keep this link private: it controls the agent. Ctrl+C stops the server.", file=out, flush=True)
    window = None
    if app:
        window = await open_window(server.launch_url())
    elif open_browser:  # (a blocking call on some systems: never on the event loop)
        threading.Thread(target=webbrowser.open, args=(server.launch_url(),), daemon=True).start()
    rt.prewarm(controller.session.model)
    try:
        if app:
            await _until_closed(window, bench)
        else:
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


IDLE_S = 60.0  # an app opened in the default browser: how long without any tab before rein stops


async def _until_closed(window: Window | None, bench: Workbench) -> None:
    """Serve while the app window is open: until its browser process exits (Ctrl+C in rein's terminal closes
    the window too), or, when the page went to the default browser (whose closing rein can't see), until no
    tab has been connected for IDLE_S."""
    if window is not None:
        await window.wait()
        return
    seen, idle = False, 0.0
    while idle < (IDLE_S if seen else 3 * IDLE_S):  # (a page that never opened: give up later, not never)
        await asyncio.sleep(1.0)
        connected = any(c.tabs for c in bench.controllers.values())
        seen = seen or connected
        idle = 0.0 if connected else idle + 1.0
