"""rein web in a real browser: connecting, approvals, a dropped stream, paged replay, streaming, and the
workbench around the chat (views, the activity panel, settings, the slash palette, projects).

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
from rein.web.workbench import Workbench

pytestmark = pytest.mark.skipif(
    os.environ.get("REIN_BROWSER_TESTS") != "1", reason="browser tests run with REIN_BROWSER_TESTS=1"
)
TIMEOUT_MS = 15_000


class Served:
    """rein web on a thread of its own, so the test's synchronous browser calls can wait on it."""

    def __init__(
        self,
        project: Path,
        script: list[Any],
        *,
        turns: int = 0,
        chunk: int = 16,
        delay: float = 0.0,
        pack: str | None = None,
        projects: bool = False,
        model: str | None = None,
    ):
        self.opts: dict[str, Any] = {"pack": pack, "projects": projects, "model": model}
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
        overrides: dict[str, Any] = {"pack": self.opts["pack"]} if self.opts["pack"] else {}
        if self.opts["model"]:
            overrides["model"] = {"name": self.opts["model"]}
        self.rt = await Runtime.create(
            cwd=project, overrides=overrides or None, provider=provider, persist=True, start_mcp=False
        )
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
        self.bench: Workbench | None = None
        if self.opts["projects"]:  # several folders, as `rein web` serves them

            async def factory(path: Path, pack: str | None = None) -> Runtime:
                over = {"pack": pack} if pack else None
                return await Runtime.create(
                    cwd=path, overrides=over, provider=FakeProvider([]), start_mcp=False
                )

            self.bench = Workbench(self.ctl, factory)
        self.server = WebServer(self.bench or self.ctl)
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
            if self.bench is not None:
                await self.bench.aclose()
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
def page(browser: Any, serve: Any) -> Iterator[Any]:
    # (`serve` first, so the page closes before its servers stop: a request in between, such as the
    # event stream reconnecting, would log a refused connection)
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


def test_the_task_label_shows_what_is_in_progress(page: Any, serve: Any) -> None:
    todos = [
        {"content": "Run the tests", "status": "completed"},
        {"content": "Fix the parser", "status": "in_progress", "active_form": "Fixing the parser"},
        {"content": "Update the docs", "status": "pending"},
    ]
    s = serve([[tool("todo_write", todos=todos)], [text("Working on it.")]])
    page.goto(s.url)
    send(page, "fix it")
    page.wait_for_selector("text=Working on it.")
    idle(page)
    assert page.inner_text("#tasks-label") == "Fixing the parser"  # active_form, the model's own wording
    assert page.locator("#tasks-list li").count() == 3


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
        """async () => {
          const { Prose } = await import('/js/md.js');
          const host = document.createElement('div');
          const p = new Prose(host, () => {});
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


# ---------------------------------------------------------------------------- the workbench


def open_panel(page: Any, tab: str) -> None:
    if page.locator(".app.with-panel").count() == 0:
        page.click("#panel-toggle")
    page.click(f'.panel-tabs .tab:has-text("{tab}")')


def test_ops_incident_board_and_a_subagents_transcript(page: Any, serve: Any) -> None:
    s = serve(
        [
            [text("Opening it."), tool("incident", action="open", title="API down", severity="sev1")],
            [tool("task", description="scan the logs", prompt="Look for errors in the logs.")],
            [text("Nothing odd in the logs.")],  # the sub-agent's answer
            [text("Done looking.")],
        ],
        pack="ops",
    )
    page.goto(s.url)
    page.wait_for_selector("#starters button")  # the pack's starters on an empty chat
    send(page, "the api is down")
    page.wait_for_selector("text=Done looking.")
    idle(page)
    # The ops pack has an incident workspace: the board and its state are there (no second copy as a chip).
    page.wait_for_selector('#bar-slot:has-text("SEV1")')
    assert page.locator("#incident-chip").is_hidden()
    page.wait_for_selector('#bar-slot .bar-title:has-text("API down")')  # (the panel's tab gives way to it)
    open_panel(page, "Agents")
    page.click('.panel-body .list-row:has-text("scan the logs")')
    page.wait_for_selector(".panel-body >> text=Nothing odd in the logs.")
    page.click('.panel-body >> text="All sub-agents"')
    page.wait_for_selector('.panel-body .list-row:has-text("scan the logs")')
    # the chat's own link to the transcript opens the same view
    page.evaluate("document.querySelector('.sub-open').click()")
    page.wait_for_selector(".panel-body >> text=Nothing odd in the logs.")
    open_panel(page, "Audit")
    page.wait_for_selector(".panel-body .audit-row")
    audit = page.inner_text(".panel-body")
    assert "incident(open" in audit and "task(" in audit  # both calls recorded with their decision


def test_panel_tabs_show_context_changes_and_environment(page: Any, serve: Any, project: Path) -> None:
    (project / "notes.txt").write_text("alpha\n")
    s = serve(
        [
            [tool("read_file", path="notes.txt")],
            [tool("edit_file", path="notes.txt", old_string="alpha", new_string="beta")],
            [text("Edited.")],
        ]
    )
    page.goto(s.url)
    send(page, "change it")
    page.wait_for_selector(".ask .btn.primary")
    page.click(".ask .btn.primary")
    page.wait_for_selector("text=Edited.")
    idle(page)
    open_panel(page, "Context")
    page.wait_for_selector(".panel-body .meter-head")
    assert "tokens" in page.inner_text(".panel-body .meter-head")
    open_panel(page, "Changes")
    page.wait_for_selector(".panel-body >> text=notes.txt")
    diff = page.inner_text(".panel-body").replace(" ", "")
    assert "-alpha" in diff and "+beta" in diff
    open_panel(page, "Environment")
    page.wait_for_selector('.panel-body button:has-text("Trust this project")')
    assert str(project.resolve()) in page.inner_text(".panel-body")
    assert page.locator('.panel-tabs .tab:has-text("Incident")').count() == 0  # no ops pack here


def test_views_library_artifacts_projects_and_plugins(page: Any, serve: Any, project: Path) -> None:
    (project / "config").mkdir()
    (project / "config" / "app.toml").write_text('name = "shop"\n')
    (project / ".env").write_text("A=1\n")
    s = serve([])
    page.goto(s.url)
    page.wait_for_selector("#model-btn span")
    page.click('.side-nav [data-view="library"]')
    page.click('.split-list .list-row:has-text("config")')
    page.click('.split-list .list-row:has-text("app.toml")')
    page.wait_for_selector('.split-preview >> text=name = "shop"')
    assert page.locator("#chat").is_hidden()
    page.click('.side-nav [data-view="library"]')
    secret = page.locator('.split-list .list-row:has-text(".env")')
    assert secret.is_disabled()  # listed, never previewed or attached
    page.click('.side-nav [data-view="artifacts"]')
    page.wait_for_selector('.view-label:has-text("Artifacts")')
    page.click('.side-nav [data-view="projects"]')
    page.wait_for_selector(f'.project-card:has-text("{project.name}")')
    page.click('.side-nav [data-view="plugins"]')
    for title in (
        "Ops troubleshooting",
        "Software engineering",
        "Data engineering and analytics",
        "Financial data analysis",
        "Healthcare data handling",
        "No domain pack",
    ):
        page.wait_for_selector(f'.pack-card:has-text("{title}")')
    page.click("#new-chat")
    page.wait_for_selector("#chat:not([hidden])")


def test_a_reconciliation_shows_its_result_and_comes_back_after_a_reload(
    page: Any, serve: Any, project: Path
) -> None:
    (project / "bank.csv").write_text(
        "date,reference,amount\n2026-11-02,INV-1,5.00\n2026-11-03,CHQ 1,7.00\n2026-11-04,CHQ 2,7.00\n"
    )
    (project / "ledger.csv").write_text(
        "date,reference,amount\n2026-11-02,INV-1,5.00\n2026-11-03,INV-2,7.00\n"
    )
    s = serve(
        [[tool("reconcile", left="bank.csv", right="ledger.csv")], [text("Two cheques for one line.")]],
        pack="finance",
    )
    page.goto(s.url)
    send(page, "reconcile")
    page.wait_for_selector("text=Two cheques for one line.")
    idle(page)
    view = page.locator(".thread .recon")

    def section(title: str) -> Any:
        return view.locator(f".recon-section:has(> summary .recon-title:text-is('{title}'))")

    # What needs a decision is open; the evidence of what matched is a click away.
    assert section("Needs review").get_attribute("open") is not None
    assert section("Unmatched").get_attribute("open") is not None
    assert section("Matched").get_attribute("open") is None
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    assert view.locator(".recon-head .badge").inner_text() == "Differences"
    assert "ties out" in view.locator(".recon-tieout").inner_text()
    review = section("Needs review").inner_text()
    assert "Ambiguous" in review and "3, 4" in review  # rows are file lines: the header is line 1
    page.reload()
    page.wait_for_selector(".thread .recon", state="attached")  # rebuilt from the saved report
    page.click('.side-nav [data-view="artifacts"]')
    page.click('.split-list .list-row:has-text("Reconciliation")')
    page.wait_for_selector(".split-preview .recon")
    assert "bank.csv ↔ ledger.csv" in page.inner_text(".split-preview .recon-head")


def test_rows_the_rules_left_open_can_be_matched_by_hand(page: Any, serve: Any, project: Path) -> None:
    (project / "bank.csv").write_text(
        "date,reference,amount\n2026-11-20,CHQ 1,40.00\n2026-11-21,CHQ 2,40.00\n"
    )
    (project / "ledger.csv").write_text("date,reference,amount\n2026-11-20,INV-6001,40.00\n")
    s = serve(
        [[tool("reconcile", left="bank.csv", right="ledger.csv")], [text("One cheque to match.")]],
        pack="finance",
    )
    page.goto(s.url)
    send(page, "reconcile")
    page.wait_for_selector("text=One cheque to match.")
    idle(page)
    page.click('#layout-switch button[aria-label="Chat"]')  # (the finance pack opens in its workspace)
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    view = page.locator(".thread .recon")
    bar = view.locator(".recon-resolve")
    assert bar.is_hidden()  # nothing chosen yet
    view.get_by_label("Choose bank.csv row 2").check()
    view.get_by_label("Choose bank.csv row 3").check()
    view.get_by_label("Choose ledger.csv row 2").check()
    assert "Difference 40.00" in bar.inner_text() and bar.locator("button").is_disabled()
    view.get_by_label("Choose bank.csv row 3").uncheck()
    assert "balances" in bar.inner_text() and bar.locator("button").is_disabled()  # still needs a reason
    bar.get_by_label("Reason for the match").fill("Cheque 1 paid INV-6001 (remittance advice)")
    bar.locator("button").click()
    page.wait_for_selector(
        ".thread .recon .recon-decided", state="attached"
    )  # replaced by the updated report
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    updated = page.locator(".thread .recon")
    assert "manual 1" in updated.locator(".recon-rules").inner_text()
    unmatched = updated.locator(
        ".recon-section:has(> summary .recon-title:text-is('Unmatched'))"
    ).inner_text()
    assert "CHQ 2" in unmatched and "CHQ 1" not in unmatched
    assert "Cheque 1 paid INV-6001" in updated.locator(".recon-decided").inner_text()


def test_a_long_list_is_paged_and_a_match_by_hand_can_be_undone(page: Any, serve: Any, project: Path) -> None:
    rows = "".join(f"2026-11-01,B{i},{i}.00\n" for i in range(1, 251))
    # CHQ 1 is dated first, so it sorts onto page 1; INV-6001, on the ledger side, is the very last row.
    # Four weeks apart: no rule pairs them by itself.
    (project / "bank.csv").write_text("date,reference,amount\n2026-10-31,CHQ 1,40.00\n" + rows)
    (project / "ledger.csv").write_text("date,reference,amount\n2026-11-28,INV-6001,40.00\n")
    s = serve(
        [[tool("reconcile", left="bank.csv", right="ledger.csv")], [text("Many open rows.")]], pack="finance"
    )
    page.goto(s.url)
    send(page, "reconcile")
    page.wait_for_selector("text=Many open rows.")
    idle(page)
    page.on("dialog", lambda d: d.accept())
    # The finance pack opens in its workspace; the full report with its paging is the chat's, full width.
    page.click('#layout-switch button[aria-label="Chat"]')
    checkboxes = "() => document.querySelectorAll('.thread .recon .recon-table input[type=checkbox]').length"
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    assert page.evaluate(checkboxes) == 200  # 252 open rows, the first page of 200 in the chat
    view = page.locator(".thread .recon")
    pager = view.locator(".recon-pager")
    assert "Rows 1–200 of 252" in pager.inner_text()
    view.get_by_label("Choose bank.csv row 2", exact=True).check()  # chosen on the first page
    pager.get_by_role("button", name="Last").click()
    page.wait_for_function(f"() => ({checkboxes})() === 52")
    assert "Rows 201–252 of 252" in pager.inner_text()
    view.get_by_label("Choose ledger.csv row 2", exact=True).check()  # the last row, on the last page
    assert "1 row, 40.00 · ledger.csv: 1 row, 40.00" in view.locator(".recon-resolve-state").inner_text()
    view.get_by_label("Reason for the match").fill("Cheque 1 paid INV-6001")
    view.locator(".recon-resolve button").click()
    page.wait_for_selector(".thread .recon .recon-undo", state="attached")
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    page.locator(".thread .recon .recon-undo").click()
    page.wait_for_function("() => !document.querySelector('.thread .recon .recon-undo')")
    assert page.locator(".thread .recon .recon-decided").count() == 0  # undone: no match by hand left


def test_a_call_shows_what_was_redacted_and_where_it_went(page: Any, serve: Any, project: Path) -> None:
    (project / "note.txt").write_text("Patient: Jane Doe\nAdmitted 2026-11-02 with asthma.\n")
    s = serve(
        [[tool("read_file", path="note.txt")], [text("Asthma admission.")]],
        pack="healthcare",
        model="ollama/llama3",
    )
    page.goto(s.url)
    send(page, "summarise")
    page.wait_for_selector("text=Asthma admission.")
    idle(page)
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    note = page.locator(".thread .redaction")
    assert [b.inner_text() for b in note.locator(".badge").all()] == ["date 1", "name 1"]
    assert "runs on this machine (localhost)" in note.inner_text()
    assert "· redacted" not in page.inner_text(".thread .tool .summary")  # said once, by the note
    page.reload()
    page.wait_for_selector(".thread .redaction", state="attached")
    # Replayed: the counts, not a destination (the chat's model may have changed since).
    assert page.locator(".thread .redaction-dest").count() == 0


def test_a_checks_result_shows_every_failure_and_the_output(page: Any, serve: Any, project: Path) -> None:
    import sys

    from .conftest import write_config

    failures = "".join(f"print('FAILED t.py::case_{i} - boom')\n" for i in range(8))
    (project / "check.py").write_text(f"import sys\n{failures}print('8 failed in 0.1s')\nsys.exit(1)\n")
    command = f"{Path(sys.executable).as_posix()} check.py"
    write_config(project, f"[checks]\ntest = '{command}'\n[permissions]\nallow = ['bash({command})']\n")
    s = serve([[tool("run_checks", check="test")], [text("Eight failures.")]], pack="software")
    page.goto(s.url)
    send(page, "run the tests")
    page.wait_for_selector("text=Eight failures.")
    idle(page)
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    view = page.locator(".thread .check")
    assert view.locator(".check-head .badge").inner_text() == "Failed"
    assert "8 failed" in view.locator(".check-summary").inner_text()
    assert view.locator(".check-out").first.inner_text().count("FAILED t.py::case_") == 8  # all, not five
    page.reload()
    page.wait_for_selector(".thread .check", state="attached")  # the same view, from the stored text


def test_a_listed_server_still_gets_the_redaction_caveat(
    page: Any, serve: Any, project: Path, rein_home: Path
) -> None:
    (rein_home / "config.toml").write_text(
        '[providers.lab]\nbase_url = "http://10.0.4.2:8000/v1"\n\n[packs.healthcare]\nlocal_hosts = ["10.0.4.2"]\n'
    )
    (project / "note.txt").write_text("Patient: Jane Doe\nAdmitted 2026-11-02 with asthma.\n")
    s = serve([[tool("read_file", path="note.txt")], [text("Asthma.")]], pack="healthcare", model="lab/qwen3")
    page.goto(s.url)
    send(page, "summarise")
    page.wait_for_selector("text=Asthma.")
    idle(page)
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    note = page.locator(".thread .redaction-dest")
    assert "a server you listed for this pack" in note.inner_text()
    assert "is not found" in note.inner_text()  # the residual holds for any other machine
    assert "warn" in (note.get_attribute("class") or "")


def test_settings_save_instructions_memory_and_mode(page: Any, serve: Any, rein_home: Path) -> None:
    s = serve([])
    page.goto(s.url)
    page.wait_for_selector("#model-btn span")
    page.click("#settings-btn")  # the sidebar's foot: a menu, Settings first
    page.click('.menu .menu-item:has-text("Settings")')
    page.wait_for_selector("dialog#settings[open]")
    page.click('dialog#settings .seg button:has-text("Dark")')
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    page.click('#settings-nav button:has-text("Instructions")')
    page.fill("dialog#settings textarea", "Answer in British English.")
    page.click('dialog#settings button:has-text("Save")')
    page.wait_for_selector("#toast:has-text('Saved')")
    assert (rein_home / "AGENTS.md").read_text().strip() == "Answer in British English."
    page.click('#settings-nav button:has-text("Memory")')
    page.fill('dialog#settings input[aria-label="New memory"]', "The staging database is db-stg-2.")
    page.click('dialog#settings button:has-text("Remember")')
    row = 'dialog#settings .kv-row:has-text("db-stg-2")'
    page.wait_for_selector(row)
    page.click(f'{row} button[aria-label="Forget this memory"]')
    page.wait_for_selector(row, state="detached")
    page.click('#settings-nav button:has-text("Usage")')
    page.wait_for_selector("dialog#settings >> text=Model calls")
    page.click('#settings-nav button:has-text("Permissions")')
    page.click('dialog#settings .seg button:has-text("Plan only")')
    page.wait_for_selector('#mode[data-mode="plan"]')
    page.keyboard.press("Escape")
    page.wait_for_selector("dialog#settings", state="hidden")


def test_slash_palette_filters_and_inserts(page: Any, serve: Any) -> None:
    s = serve([], pack="ops")
    page.goto(s.url)
    page.wait_for_selector("#model-btn span")
    page.fill("#input", "/")
    page.wait_for_selector("#slash:not([hidden])")
    names = page.locator("#slash .slash-name").all_inner_texts()
    assert "/compact" in names and "/triage" in names  # rein's own and the pack's
    page.fill("#input", "/mode")
    page.wait_for_function(
        "() => document.querySelector('#slash .slash-item.on .slash-name')?.textContent === '/mode'"
    )
    page.fill("#input", "/tri")
    page.wait_for_function("() => document.querySelectorAll('#slash .slash-name').length === 1")
    page.press("#input", "Tab")
    assert page.input_value("#input").startswith("/triage")
    page.fill("#input", "/")
    page.wait_for_selector("#slash:not([hidden])")
    page.press("#input", "Escape")
    page.wait_for_selector("#slash", state="hidden")


def test_switching_projects_moves_the_page(page: Any, serve: Any, project: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    s = serve([], projects=True)
    page.goto(s.url)
    page.wait_for_selector("#model-btn span")
    page.click("#project-btn")
    page.fill("#project-menu input", str(other))
    page.click('#project-menu button:has-text("Add")')
    page.wait_for_selector('#project-name:text-is("other")')
    page.click('.side-nav [data-view="projects"]')
    page.wait_for_selector('.project-card.on:has-text("other")')
    page.click(f'.project-card:has-text("{project.name}") button:has-text("Open")')
    page.wait_for_selector(f'#project-name:text-is("{project.name}")')


# ---------------------------------------------------------------------------- the reconciliation workspace

WS_BANK = (
    "date,reference,description,amount\n"
    "2026-11-02,INV-1001,ACME SUPPLY,-1250.00\n"
    "2026-11-05,CHQ 1043,CHEQUE 1043,-250.00\n"
    "2026-11-12,,MONTHLY ACCOUNT FEE,-15.00\n"
)
WS_LEDGER = (
    "date,reference,description,amount\n"
    "2026-11-01,INV-1001,Acme Supply,-1250.00\n"
    "2026-11-20,INV-6001,Office chairs,-250.00\n"
)


def reconciled(page: Any, serve: Any, project: Path, after: list[Any] | None = None) -> Served:
    """A finance project whose agent has reconciled WS_BANK against WS_LEDGER, shown in the browser."""
    (project / "bank.csv").write_text(WS_BANK)
    (project / "ledger.csv").write_text(WS_LEDGER)
    s = serve(
        [
            [tool("reconcile", left="bank.csv", right="ledger.csv")],
            [text("Three rows are open.")],
            *(after or []),
        ],
        pack="finance",
    )
    page.goto(s.url)
    page.wait_for_selector(".ws-empty")  # the workspace first, before any report
    send(page, "reconcile")
    page.wait_for_selector(".ws-strip")  # the agent's report opened in the workspace by itself
    idle(page)
    return s


def test_the_workspace_takes_an_item_from_open_to_sign_off(page: Any, serve: Any, project: Path) -> None:
    reconciled(page, serve, project)
    assert page.locator(".ws-queue .ws-table tbody tr:not(.ws-evidence)").count() == 3
    assert "3 open items without a disposition" in page.inner_text(".ws-blockers")
    assert page.locator('#bar-slot button:has-text("Sign off")').is_disabled()
    # In the dock the chat's report is a summary: its detail is the workspace's.
    assert page.locator(".chat .recon .recon-section").first.is_hidden()
    # The cheque and INV-6001 are 15 days apart (no rule pairs them): match them by hand.
    page.locator("#workspace").get_by_label("Choose bank.csv row 3", exact=True).check()
    page.locator("#workspace").get_by_label("Choose ledger.csv row 3", exact=True).check()
    assert "they balance" in page.inner_text(".ws-picked")
    page.get_by_label("Reason", exact=True).fill("Cheque 1043 paid the chairs")
    page.click('.ws-actions button:has-text("Match")')
    page.wait_for_function(
        "() => document.querySelectorAll('.ws-queue .ws-table tbody tr:not(.ws-evidence)').length === 1"
    )
    # The fee: an adjustment to book.
    page.locator("#workspace").get_by_label("Choose bank.csv row 4", exact=True).check()
    page.get_by_label("Reason", exact=True).fill("Book the November account fee")
    page.select_option(".ws-disp", "adjustment")
    page.click('.ws-actions button:has-text("Apply")')
    page.wait_for_selector(".ws-note.ok")  # every item explained: ready
    assert page.locator(".ws-queue .ws-table").count() == 0 and "1 of 1 items explained" in page.inner_text(
        ".ws-strip"
    )
    page.click('.ws-filter button:has-text("Explained")')
    page.wait_for_selector('.ws-queue .ws-table .badge:text-is("Adjustment")')
    page.click('#bar-slot button:has-text("Sign off")')
    page.fill(".ws-dialog textarea", "Agreed to the November statement")
    page.click('.ws-dialog button:has-text("Sign off")')
    page.wait_for_selector('#bar-slot .badge:text-is("Signed off")')
    assert (
        page.locator(".ws-queue input[type=checkbox]").count() == 0
    )  # closed until reopened: nothing to pick
    page.click('#bar-slot button:has-text("Reopen")')
    reopen = page.locator('.ws-dialog button:has-text("Reopen")')
    assert reopen.is_disabled()  # a reason is required
    page.fill(".ws-dialog textarea", "The bank corrected the fee")
    reopen.click()
    page.wait_for_selector('#bar-slot .badge:text-is("Differences")')
    page.click('#bar-slot button[aria-label="More actions"]')  # the rest of the actions, folded
    page.click('.menu-item:has-text("workpaper")')
    page.wait_for_selector('.list-title:has-text(".workpaper.md")')  # shown among the Artifacts
    paper = next((project / ".rein" / "reconciliations").glob("*.workpaper.md")).read_text()
    assert "Book the November account fee" in paper and "Cheque 1043 paid the chairs" in paper


def test_the_agent_beside_the_workspace_is_told_what_is_selected(
    page: Any, serve: Any, project: Path
) -> None:
    s = reconciled(page, serve, project, after=[[text("That is the monthly account fee.")]])
    assert "bank.csv ↔ ledger.csv" in page.inner_text("#context-chip")
    page.locator("#workspace").get_by_label("Choose bank.csv row 4", exact=True).check()
    assert "1 selected row" in page.inner_text("#context-chip")
    page.locator(
        '.ws-queue tr:has-text("bank.csv · 4") .ws-expand'
    ).click()  # the fee's evidence, and a question
    page.click('.ws-evidence button:has-text("Ask about this row")')
    assert page.input_value("#input").startswith("What explains this row?")
    page.press("#input", "Enter")
    page.wait_for_selector("text=That is the monthly account fee.")
    idle(page)
    assert "With the workspace: 1 selected row" in page.inner_text(".thread .notes")
    sent = s.call(lambda: [m for m in s.ctl.session.messages if m["role"] == "user"][-1])
    block = next(b["text"] for b in sent["content"] if b["text"].startswith("<workspace "))
    assert "MONTHLY ACCOUNT FEE" in block  # built by the server from the saved report
    # The chip can be dismissed: the next prompt goes without the selection.
    page.click("#context-chip button")
    assert page.locator("#context-chip").is_hidden()


def test_a_row_without_a_key_is_shown_but_cannot_be_picked(page: Any, serve: Any, project: Path) -> None:
    reconciled(page, serve, project)
    # A report written before rows had keys: nothing can name the row to the server.
    path = next(p for p in (project / ".rein" / "reconciliations").glob("*.json"))
    report = json.loads(path.read_text())
    fee = next(r for r in report["unmatched"] if r.get("description") == "MONTHLY ACCOUNT FEE")
    del fee["key"]
    path.write_text(json.dumps(report))
    page.reload()
    page.wait_for_selector(".ws-strip")
    ws = page.locator("#workspace")
    assert ws.get_by_label("Choose bank.csv row 3", exact=True).count() == 1
    assert ws.get_by_label("Choose bank.csv row 4", exact=True).count() == 0  # the fee: no box
    page.locator('.ws-queue tr:has-text("bank.csv · 4") .ws-expand').click()
    assert page.locator('.ws-evidence:not([hidden]) button:has-text("Ask about this row")').count() == 0
    assert "have no key" in page.inner_text(".ws-blockers")
    ws.get_by_label("Choose every row on this page", exact=True).check()  # picks the rows that can be named
    assert "2 rows" in page.inner_text(".ws-picked")


def test_workspace_and_chat_switch_and_the_dock_folds(page: Any, serve: Any, project: Path) -> None:
    reconciled(page, serve, project)
    assert page.get_attribute("#app", "data-mode") == "workspace"
    page.click("#dock-toggle")  # the work gets the whole width
    assert page.locator("#chat").is_hidden() and page.locator("#workspace").is_visible()
    page.keyboard.press("Control+j")
    page.wait_for_selector("#chat", state="visible")
    page.click('#layout-switch button[aria-label="Chat"]')
    assert page.get_attribute("#app", "data-mode") == "chat" and page.locator("#workspace").is_hidden()
    page.reload()  # the choice is remembered for this project
    page.wait_for_selector("#model-btn span")
    page.wait_for_function("() => document.getElementById('app').dataset.mode === 'chat'")
    page.evaluate("document.querySelectorAll('.thread details').forEach((d) => (d.open = true))")
    page.click(".recon-open")  # a report in the chat opens in the workspace
    page.wait_for_selector(".ws-strip")
    assert page.get_attribute("#app", "data-mode") == "workspace"


def test_a_launch_code_opens_the_page(page: Any, serve: Any) -> None:
    s = serve([])
    url = s.call(s.server.launch_url)
    page.goto(url)
    page.wait_for_selector("#model-btn span")  # traded for the token: connected
    assert page.url.endswith("/") and page.evaluate("localStorage.getItem('rein-token')") == s.server.token
    assert not s.server.launch_codes  # used up (a second use: tests/test_desktop.py)


def test_the_incident_workspace_shows_hypotheses_with_their_evidence(page: Any, serve: Any) -> None:
    s = serve(
        [
            [
                tool(
                    "incident",
                    action="open",
                    title="Checkout 502s",
                    severity="sev2",
                    impact="11% of checkouts fail",
                )
            ],
            [tool("incident", action="hypothesis", text="DB pool exhausted")],
            [tool("incident", action="hypothesis", text="The 17:55 deploy")],
            [
                tool(
                    "incident",
                    action="evidence",
                    text="pool timeout x400",
                    hypothesis_id=1,
                    verdict="supports",
                    source="log_search",
                )
            ],
            [
                tool(
                    "incident",
                    action="evidence",
                    text="the deploy only changed logging",
                    hypothesis_id=2,
                    verdict="refutes",
                )
            ],
            [text("Two hypotheses recorded.")],
            [text("Testing H1 next.")],
        ],
        pack="ops",
    )
    page.goto(s.url)
    page.wait_for_selector(".ws-empty")  # no incident yet in this chat
    send(page, "checkout is failing")
    page.wait_for_selector("text=Two hypotheses recorded.")
    idle(page)
    page.wait_for_selector('#bar-slot .bar-title:has-text("Checkout 502s")')
    assert "SEV2 · investigating" in page.inner_text("#bar-slot")
    assert page.locator('#bar-slot button:has-text("Postmortem")').is_disabled()  # not resolved yet
    assert "11% of checkouts fail" in page.inner_text(".ws-strip")
    rows = page.locator(".ws-queue tbody tr:not(.ws-evidence)")
    assert rows.count() == 2 and "1 for · 0 against" in rows.nth(0).inner_text()
    rows.nth(1).locator(".ws-expand").click()
    page.wait_for_selector(".ws-evidence:not([hidden]) >> text=the deploy only changed logging")
    page.click('.ws-evidence:not([hidden]) button:has-text("Ask the agent to test it")')
    assert page.input_value("#input").startswith("What would confirm or rule out H2?")
    assert "1 selected item" in page.inner_text("#context-chip")
    page.press("#input", "Enter")
    page.wait_for_selector("text=Testing H1 next.")
    idle(page)
    sent = s.call(lambda: [m for m in s.ctl.session.messages if m["role"] == "user"][-1])
    block = next(b["text"] for b in sent["content"] if b["text"].startswith("<workspace "))
    assert 'name="incident"' in block and "H2 (open): The 17:55 deploy" in block and "refutes" in block
    page.click('.ws-filter button:has-text("Timeline")')
    page.wait_for_selector(".ws-timeline >> text=Incident opened: Checkout 502s")
