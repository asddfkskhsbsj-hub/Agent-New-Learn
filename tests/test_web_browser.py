"""rein web in a real browser: connecting, approvals, a dropped stream, paged replay, streaming.

Chromium drives the page through Playwright while the server runs on its own event-loop thread with a
scripted model. These run when REIN_BROWSER_TESTS=1 (CI's browser job): `pip install -e ".[dev,browser]"`,
then `python -m playwright install chromium`, or point REIN_CHROMIUM at a Chromium binary.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from rein.llm.fake import FakeProvider, text, tool
from rein.runtime import Runtime
from rein.web.controller import WebController
from rein.web.server import WebServer

pytestmark = pytest.mark.skipif(
    os.environ.get("REIN_BROWSER_TESTS") != "1", reason="browser tests run with REIN_BROWSER_TESTS=1"
)
TIMEOUT_MS = 15_000


class Served:
    """rein web on a thread of its own, so the test's synchronous browser calls can wait on it."""

    def __init__(
        self, project: Path, script: list[Any], *, turns: int = 0, chunk: int = 16, delay: float = 0.0
    ):
        self.loop = asyncio.new_event_loop()
        started = threading.Event()
        self.error: BaseException | None = None

        def run() -> None:
            asyncio.set_event_loop(self.loop)
            try:
                self.loop.run_until_complete(self._start(project, script, turns, chunk, delay))
            except BaseException as e:  # surfaced by the constructor
                self.error = e
                started.set()
                return
            started.set()
            self.loop.run_forever()

        self.thread = threading.Thread(target=run, daemon=True, name="rein-web-test")
        self.thread.start()
        assert started.wait(30), "server did not start"
        if self.error:
            raise self.error

    async def _start(self, project: Path, script: list[Any], turns: int, chunk: int, delay: float) -> None:
        provider = FakeProvider(script, chunk=chunk, delay=delay)
        self.rt = await Runtime.create(cwd=project, provider=provider, persist=True, start_mcp=False)
        session = None
        if turns:
            session = self.rt.new_session()
            for i in range(turns):
                self.rt.store.append(
                    session, {"role": "user", "content": [{"type": "text", "text": f"turn {i}"}]}
                )
                self.rt.store.append(
                    session, {"role": "assistant", "content": [{"type": "text", "text": f"answer {i}"}]}
                )
        self.ctl = WebController(self.rt, session)
        self.server = WebServer(self.ctl)
        await self.server.start()
        self.url = self.server.url

    def call(self, fn: Callable[[], Any]) -> Any:
        """Run ``fn`` on the server's loop (its state is not thread-safe) and return its result."""

        async def wrapped() -> Any:
            return fn()

        return asyncio.run_coroutine_threadsafe(wrapped(), self.loop).result(10)

    def close(self) -> None:
        async def stop() -> None:
            await self.server.aclose()
            await self.ctl.aclose()
            await self.rt.aclose()

        asyncio.run_coroutine_threadsafe(stop(), self.loop).result(30)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ.get("REIN_CHROMIUM") or None)
        yield b
        b.close()


@pytest.fixture
def serve(project: Path) -> Iterator[Callable[..., Served]]:
    servers: list[Served] = []

    def start(script: list[Any], **kw: Any) -> Served:
        s = Served(project, script, **kw)
        servers.append(s)
        return s

    yield start
    for s in servers:
        s.close()


@pytest.fixture
def page(browser: Any) -> Iterator[Any]:
    ctx = browser.new_context(viewport={"width": 1200, "height": 800})
    pg = ctx.new_page()
    pg.set_default_timeout(TIMEOUT_MS)
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.on("console", lambda m: m.type == "error" and errors.append(m.text))
    yield pg
    ctx.close()
    assert not errors, errors  # no script errors in any test


def send(page: Any, message: str) -> None:
    page.fill("#input", message)
    page.press("#input", "Enter")


def idle(page: Any) -> None:
    page.wait_for_function("() => !document.querySelector('.main').classList.contains('busy')")


# ---------------------------------------------------------------------------- tests


def test_connects_and_an_allowed_command_runs(page: Any, serve: Any, project: Path) -> None:
    s = serve([[text("Making it."), tool("bash", command="touch made.txt")], [text("Created **made.txt**.")]])
    page.goto(s.url)
    page.wait_for_selector("#model-btn span")
    assert page.url.endswith("/")  # the token left the address bar
    send(page, "make a file")
    page.wait_for_selector(".ask .btn.primary")
    assert "touch made.txt" in page.inner_text(".ask")
    page.click(".ask .btn.primary")
    page.wait_for_selector("text=Created")
    idle(page)
    assert page.locator(".ask").count() == 0  # answered cards leave the thread
    assert page.inner_text(".prose strong") == "made.txt"
    assert (project / "made.txt").exists()


def test_typing_while_asked_denies_with_your_words(page: Any, serve: Any, project: Path) -> None:
    s = serve([[tool("bash", command="rm -rf build")], [text("OK, keeping build/.")]])
    (project / "build").mkdir()
    page.goto(s.url)
    send(page, "clean up")
    page.wait_for_selector(".ask .btn.primary")
    send(page, "keep build/")  # the box answers the card: deny, with this as the instruction
    page.wait_for_selector("text=OK, keeping build/.")
    idle(page)
    assert (project / "build").is_dir()
    assert "keep build/" in s.call(lambda: json.dumps(s.ctl.session.messages))
    assert page.locator(".tool.err").count() == 1  # the denied call shows as failed


def test_a_dropped_stream_reconnects_and_rebuilds_the_page(page: Any, serve: Any) -> None:
    s = serve([[text("first answer")]])
    page.goto(s.url)
    send(page, "hello")
    page.wait_for_selector("text=first answer")
    idle(page)
    page.evaluate(
        "document.getElementById('thread').append(Object.assign(document.createElement('i'), {id: 'stale'}))"
    )
    s.call(lambda: [t.queue.put_nowait(None) for t in list(s.ctl.tabs)])  # the server drops every stream
    page.wait_for_function("() => !document.getElementById('stale')")  # a fresh Hello rebuilt the thread
    page.wait_for_selector("#conn", state="hidden")
    assert page.locator(".user").count() == 1 and page.get_by_text("first answer").count() == 1


def test_replay_loads_earlier_turns_in_order(page: Any, serve: Any) -> None:
    s = serve([], turns=45)
    page.goto(s.url)
    page.wait_for_selector("#earlier")
    users = lambda: page.locator(".user").all_inner_texts()  # noqa: E731
    assert users() == [f"turn {i}" for i in range(25, 45)]
    page.evaluate("document.getElementById('scroll').scrollTop = 0")
    page.click("#earlier")
    page.wait_for_function("() => document.querySelectorAll('.user').length === 40")
    assert page.evaluate("document.getElementById('scroll').scrollTop") > 0  # the reader keeps their place
    page.click("#earlier")
    page.wait_for_function("() => document.querySelectorAll('.user').length === 45")
    assert users() == [f"turn {i}" for i in range(45)]  # no gaps, no repeats
    assert page.locator("#earlier").count() == 0


def test_streamed_code_blocks_grow_in_place(page: Any, serve: Any) -> None:
    body = "".join(f"x_{i} = {i}  # line\n" for i in range(3000))
    answer = (
        "Here is the module:\n\n```python\n" + body[:30_000] + "~~~\n\nstill code\n" + body[30_000:]
        + "```\n\nAnd **done**.\n"
    )  # fmt: skip
    s = serve([[text(answer)]], chunk=64, delay=0.004)
    page.goto(s.url)
    send(page, "write it")
    page.wait_for_selector(".prose.streaming .code code")
    samples = page.evaluate(
        """() => new Promise((resolve) => {
          const seen = [];
          const t = setInterval(() => {
            const node = document.querySelector('.prose.streaming .code code');
            if (!node) { clearInterval(t); resolve(seen); return; }
            window.__first ||= node;
            seen.push([node === window.__first, node.textContent.length]);
            if (seen.length >= 6) { clearInterval(t); resolve(seen); }
          }, 60);
        })"""
    )
    assert len(samples) >= 3, samples
    assert all(same for same, _ in samples), "the open code box was rebuilt instead of appended to"
    lengths = [n for _, n in samples]
    assert lengths == sorted(lengths) and lengths[-1] > lengths[0]
    idle(page)
    code = page.inner_text(".prose .code code")
    assert code.count("# line") == 3000 and "~~~\n\nstill code" in code  # a ~~~ line is content here
    assert page.inner_text(".prose strong") == "done"


def test_a_huge_open_code_block_costs_what_arrives(page: Any, serve: Any) -> None:
    s = serve([])
    page.goto(s.url)
    page.wait_for_selector("#model-btn span")
    ms = page.evaluate(
        """() => {
          const host = document.createElement('div');
          const p = new window.reinMarkdown.Prose(host, () => {});
          const line = 'value = compute(index, total)  # 40 characters of code\\n';
          const t0 = performance.now();
          p.append('```python\\n');
          for (let i = 0; i < 20000; i++) { p.append(line); p.render(); }  // ~1 MB, one render per delta
          const ms = performance.now() - t0;
          const shown = host.querySelector('code').textContent.length;
          return shown === 20000 * line.length ? ms : -1;
        }"""
    )
    assert ms >= 0, "the code box lost text"
    # ~25 ms here; re-parsing the open tail on each render (the earlier way) took ~25,000 ms.
    assert ms < 2000, f"20,000 renders of a growing 1 MB code block took {ms:.0f} ms"
