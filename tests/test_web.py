"""The browser frontend: request checks, a turn with approvals, interrupts, replay and session rules."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bosun.core.messages import validate_history
from bosun.core.permissions import describe_rule
from bosun.core.session import SessionNotFound
from bosun.llm.fake import FakeProvider, FakeTurn, text, tool
from bosun.web import controller as web_controller
from bosun.web.controller import Tab, WebController, transcript_events
from bosun.web.server import WebServer, _merge_text, _sse


class Client:
    """A raw HTTP/1.1 client: the server closes each connection after one response."""

    def __init__(self, server: WebServer) -> None:
        self.port = server.port
        self.token = server.token
        self.auth = f"Bearer {server.token}"
        self.origin = f"http://127.0.0.1:{server.port}"

    async def raw(
        self, method: str, path: str, headers: dict[str, str], body: bytes = b""
    ) -> tuple[int, str, bytes]:
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        h = {"Host": f"127.0.0.1:{self.port}", **headers}
        if body:
            h["Content-Length"] = str(len(body))
        w.write(
            f"{method} {path} HTTP/1.1\r\n".encode() + "".join(f"{k}: {v}\r\n" for k, v in h.items()).encode()
        )
        w.write(b"\r\n" + body)
        await w.drain()
        data = await asyncio.wait_for(r.read(), 5)
        w.close()
        head, _, rest = data.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), head.decode("latin-1"), rest

    async def post(
        self, name: str, data: dict[str, Any] | None = None, **over: str
    ) -> tuple[int, dict[str, Any]]:
        headers = {
            "Authorization": self.auth,
            "Origin": self.origin,
            "Content-Type": "application/json",
            **over,
        }
        status, _, body = await self.raw("POST", f"/api/{name}", headers, json.dumps(data or {}).encode())
        return status, json.loads(body or b"{}")

    async def events(self, sink: list[dict[str, Any]]) -> None:
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(
            f"GET /api/events?token={self.token} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode()
        )
        await w.drain()
        try:
            while line := await r.readline():
                if line.startswith(b"data: "):
                    sink.append(json.loads(line[6:]))
        finally:
            w.close()


async def until(cond: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


def types(evs: list[dict[str, Any]]) -> list[str]:
    return [e["type"] for e in evs]


@pytest.fixture
async def web(make_runtime: Any):
    started: list[tuple[WebServer, WebController, list[asyncio.Task[Any]]]] = []

    async def start(script: list[Any]) -> tuple[WebServer, WebController, Client, list[dict[str, Any]]]:
        rt = await make_runtime(provider=FakeProvider(script))
        ctl = WebController(rt)
        server = WebServer(ctl)
        await server.start()
        client = Client(server)
        sink: list[dict[str, Any]] = []
        reader = asyncio.create_task(client.events(sink))
        started.append((server, ctl, [reader]))
        await until(lambda: bool(sink))  # the Hello
        return server, ctl, client, sink

    yield start
    for server, ctl, tasks in started:
        for t in tasks:
            t.cancel()
        await server.aclose()
        await ctl.aclose()


# ---------------------------------------------------------------------------- request checks


async def test_requests_need_the_token_this_host_and_this_origin(web: Any) -> None:
    server, _, c, _ = await web([])
    good = {"Authorization": c.auth}
    assert server.url.endswith(f"/#token={server.token}")  # a fragment: browsers never send it anywhere
    status, head, page = await c.raw("GET", "/", {})
    assert status == 200 and b"app.js" in page and "set-cookie" not in head.lower()  # nothing secret in it
    assert (await c.raw("GET", "/api/events", {}))[0] == 401
    assert (await c.raw("GET", "/api/events?token=wrong", {}))[0] == 401
    assert (await c.post("ping", Authorization=f"Basic {server.token}"))[0] == 401
    assert (await c.post("ping", Authorization="Bearer wrong"))[0] == 401
    assert (await c.post("ping", Authorization=""))[0] == 401
    assert (await c.post("ping"))[0] == 200
    rebound = await c.raw("GET", "/", {**good, "Host": f"evil.example:{server.port}"})
    assert rebound[0] == 403  # DNS rebinding
    assert (await c.post("mode", {"mode": "plan"}, Origin="http://evil.example"))[0] == 403
    assert (await c.post("mode", {"mode": "plan"}, Origin=""))[0] == 403
    assert (await c.post("mode", {"mode": "plan"}, **{"Content-Type": "text/plain"}))[0] == 415
    assert (await c.post("mode", {"mode": "yolo"}))[0] == 400
    assert (await c.raw("PUT", "/", good))[0] == 405
    assert (await c.raw("GET", "/../../etc/passwd", good))[0] == 404
    status, head, _ = await c.raw("GET", "/app.js", good)
    assert status == 200 and "script-src 'self'" in head and "nosniff" in head
    big = b'{"text": "' + b"a" * 1_100_000 + b'"}'
    assert (
        await c.raw(
            "POST", "/api/prompt", {**good, "Origin": c.origin, "Content-Type": "application/json"}, big
        )
    )[0] == 413


def test_the_server_refuses_to_listen_beyond_loopback(make_runtime: Any) -> None:
    with pytest.raises(ValueError, match="loopback"):
        WebServer(object(), host="0.0.0.0")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------- turns


async def test_a_turn_streams_events_and_waits_for_approval(web: Any, project: Path) -> None:
    _, ctl, c, evs = await web(
        [[text("Making it."), tool("bash", command="touch made.txt")], [text("Created **made.txt**.")]]
    )
    assert evs[0]["type"] == "Hello" and evs[0]["state"]["busy"] is False
    assert (await c.post("prompt", {"text": "make a file"}))[0] == 200
    await until(lambda: "Approval" in types(evs))
    ask = next(e for e in evs if e["type"] == "Approval")
    assert ask["tool"] == "bash" and "touch made.txt" in ask["detail"]
    assert (await c.post("prompt", {"text": "again"}))[0] == 409  # busy
    assert (await c.post("approve", {"id": ask["id"], "choice": "allow"}))[0] == 200
    await until(lambda: "TurnEnded" in types(evs))
    seq = types(evs)
    for a, b in [("User", "TextDelta"), ("ToolCallReady", "Approval"), ("Approval", "ApprovalDone"),
                 ("ApprovalDone", "ToolCallFinished"), ("ToolCallFinished", "TurnEnded")]:  # fmt: skip
        assert seq.index(a) < seq.index(b), (a, b, seq)
    assert (project / "made.txt").exists()
    await until(lambda: evs[-1]["type"] == "State" and not evs[-1]["busy"])
    assert (await c.post("approve", {"id": ask["id"], "choice": "allow"}))[0] == 400  # answered already
    validate_history(ctl.session.messages)


async def test_deny_with_feedback_reaches_the_model(web: Any, project: Path) -> None:
    provider_script = [[tool("bash", command="rm -rf build")], [text("OK, I won't.")]]
    _, ctl, c, evs = await web(provider_script)
    await c.post("prompt", {"text": "clean up"})
    await until(lambda: "Approval" in types(evs))
    aid = next(e for e in evs if e["type"] == "Approval")["id"]
    assert (await c.post("approve", {"id": aid, "choice": "deny", "feedback": "keep build/"}))[0] == 200
    await until(lambda: "TurnEnded" in types(evs))
    finished = next(e for e in evs if e["type"] == "ToolCallFinished")
    assert finished["is_error"]
    assert "keep build/" in json.dumps(ctl.session.messages)


async def test_interrupt_cancels_the_turn_and_leaves_a_valid_transcript(web: Any) -> None:
    _, ctl, c, evs = await web([FakeTurn([text("slow answer")], delay=30)])
    await c.post("prompt", {"text": "take your time"})
    await until(lambda: ctl.busy)
    assert (await c.post("session/new"))[0] == 409  # no switching mid-turn
    assert (await c.post("interrupt"))[0] == 200
    await until(lambda: "Interrupted" in types(evs) and not ctl.busy)
    validate_history(ctl.session.messages)
    assert (await c.post("interrupt"))[0] == 200  # idle: a no-op, not an error


async def test_a_late_tab_gets_the_transcript_and_the_running_turn(web: Any) -> None:
    _, ctl, c, evs = await web([[text("First "), text("answer.")], FakeTurn([text("second")], delay=30)])
    await c.post("prompt", {"text": "one"})
    await until(lambda: "TurnEnded" in types(evs))
    await until(lambda: not ctl.busy)
    await c.post("prompt", {"text": "two"})
    await until(lambda: ctl.busy and "User" in types(ctl.turn_log))
    late: list[dict[str, Any]] = []
    task = asyncio.create_task(c.events(late))
    try:
        await until(lambda: bool(late))
        hello = late[0]
        replay = types(hello["events"])
        assert replay.count("User") == 2  # the stored turn, then the running one from the turn log
        assert replay.count("TurnEnded") == 1  # only the stored turn has ended
        assert replay.index("TurnEnded") < len(replay) - 1 - replay[::-1].index("User")
        stored = hello["events"][: replay.index("TurnEnded")]
        assert [e["type"] for e in stored].count("TextEnd") == 1  # two text blocks, one run of text
        assert "".join(e["text"] for e in stored if e["type"] == "TextDelta") == "First answer."
    finally:
        task.cancel()
        ctl.interrupt()


async def test_open_session_takes_exact_ids_of_this_project_only(web: Any) -> None:
    _, ctl, c, _ = await web([])
    other = ctl.rt.store.create("/some/other/project", "claude-opus-5-5")
    child = ctl.rt.store.create(str(ctl.rt.root), "claude-opus-5-5", parent_id=ctl.session.id)
    for ref in ("", "../../etc", other.id, child.id, ctl.session.id[:6], "x" * 65):
        status, _ = await c.post("session/open", {"id": ref})
        assert status in (400, 404), ref
    assert (await c.post("session/open", {"id": 42}))[0] == 400  # not a string


async def test_effort_mode_and_model_changes_reach_every_tab(web: Any) -> None:
    _, ctl, c, evs = await web([])
    assert (await c.post("effort", {"effort": "high"}))[0] == 200
    assert (await c.post("mode", {"mode": "plan"}))[0] == 200
    assert (await c.post("model", {"model": "gpt-5.4-mini"}))[0] == 200
    assert (await c.post("model", {"model": "two words"}))[0] == 400
    await until(lambda: any(e["type"] == "State" and e["model"] == "gpt-5.4-mini" for e in evs))
    st = [e for e in evs if e["type"] == "State"][-1]
    assert st["mode"] == "plan" and st["effort"] in ("high", ctl.agent.current_effort)
    assert (await c.post("prompt", {"text": "/help"}))[0] == 200
    await until(lambda: any(e["type"] == "Notice" and "/compact" in e["text"] for e in evs))


# ---------------------------------------------------------------------------- pieces


def test_transcript_replay_hides_bosun_wrappers_but_not_user_text(make_runtime: Any) -> None:
    rt: Any = type("Rt", (), {"registry": type("R", (), {"get": staticmethod(lambda n: None)})()})()
    session: Any = type("S", (), {})()
    session.messages = [
        {"role": "user", "content": [{"type": "text", "text": '<file path="a.py">\nx\n</file>'},
                                     {"type": "text", "text": "<div> is broken"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Looking."},
                                          {"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "ls"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "a.py\nb.py"},
                                     {"type": "text", "text": "<system-reminder>\nx\n</system-reminder>"}]},
    ]  # fmt: skip
    session.kinds = ["message"] * 3
    evs = transcript_events(session, rt)
    assert [e["type"] for e in evs] == ["User", "TextDelta", "ToolCallReady", "ToolCallFinished", "TurnEnded"]
    assert evs[0]["text"] == "<div> is broken" and evs[0]["notes"][0]["text"] == "1 attachment"
    assert evs[3]["summary"] == "a.py" and not evs[3]["is_error"]


def test_events_are_one_ascii_line_and_text_bursts_merge() -> None:
    line = _sse({"type": "TextDelta", "text": "a\nb\r \udcff"})
    assert line.count(b"\n") == 2 and line.endswith(b"\n\n") and line.isascii()
    merged = _merge_text([{"type": "TextDelta", "text": "a"}, {"type": "TextDelta", "text": "b"},
                          {"type": "Usage"}, {"type": "TextDelta", "text": "c"}])  # fmt: skip
    assert merged == [
        {"type": "TextDelta", "text": "ab"},
        {"type": "Usage"},
        {"type": "TextDelta", "text": "c"},
    ]


def test_a_tab_that_falls_behind_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_controller, "MAX_QUEUE", 3)
    tab = Tab()
    assert all(tab.send({"type": "x"}) for _ in range(3))
    assert not tab.send({"type": "x"})
    items = [tab.queue.get_nowait() for _ in range(tab.queue.qsize())]
    assert items[-1] is None  # the reader closes; the browser reconnects with a fresh Hello


def test_always_allow_wording_names_the_scope_once() -> None:
    assert describe_rule("bash(npm test:*)") == "`npm test` commands in this project"
    assert (
        describe_rule("bash(npm test:*)", persist=False) == "`npm test` commands for the rest of this session"
    )
    assert describe_rule("mode:accept-edits", persist=False) == "edits for the rest of this session"


def test_bosun_web_rejects_headless_flags() -> None:
    from bosun.cli import main

    assert main(["web", "-p", "hi"]) == 2
    assert main(["web", "--port", "70000"]) == 2


# ---------------------------------------------------------------------------- paged replay


def _long_session(rt: Any, turns: int) -> Any:
    s = rt.new_session()
    for i in range(turns):
        rt.store.append(s, {"role": "user", "content": [{"type": "text", "text": f"turn {i}"}]})
        rt.store.append(s, {"role": "assistant", "content": [{"type": "text", "text": f"answer {i}"}]})
    return s


def _users(evs: list[dict[str, Any]]) -> list[str]:
    return [e["text"] for e in evs if e["type"] == "User"]


async def test_replay_pages_back_through_the_whole_transcript_without_gaps(make_runtime: Any) -> None:
    rt = await make_runtime()
    s = _long_session(rt, 45)
    ctl = WebController(rt, s)
    hello = ctl.hello()
    assert _users(hello["events"]) == [f"turn {i}" for i in range(25, 45)]  # the last PAGE_TURNS turns
    pages, before = [hello["events"]], hello["before"]
    while before:
        page = ctl.history(s.id, before)
        assert page["before"] < before
        pages.insert(0, page["events"])
        before = page["before"]
    assert len(pages) == 3
    assert [t for p in pages for t in _users(p)] == [f"turn {i}" for i in range(45)]  # all, once, in order
    assert all(p[-1]["type"] == "TurnEnded" for p in pages)  # each page closes its last turn
    assert len(s.messages) == 90  # nothing was dropped to make the pages


async def test_history_takes_only_this_chats_turn_starts(make_runtime: Any) -> None:
    rt = await make_runtime()
    s = _long_session(rt, 25)
    ctl = WebController(rt, s)
    before = ctl.hello()["before"]
    assert before == 10  # turn 5 starts at message 10
    for bad in (11, before - 1, -1, True, "10", None, 10**9):  # an answer, not a turn start, or junk
        with pytest.raises(ValueError):
            ctl.history(s.id, bad)
    with pytest.raises(SessionNotFound):
        ctl.history("some-other-chat", before)


async def test_history_over_http(web: Any) -> None:
    _, ctl, c, _ = await web([])
    for i in range(23):
        ctl.rt.store.append(ctl.session, {"role": "user", "content": [{"type": "text", "text": f"q{i}"}]})
        ctl.rt.store.append(ctl.session, {"role": "assistant", "content": [{"type": "text", "text": "a"}]})
    before = ctl.hello()["before"]
    status, page = await c.post("history", {"session": ctl.session.id, "before": before})
    assert status == 200 and page["before"] == 0 and _users(page["events"]) == ["q0", "q1", "q2"]
    assert (await c.post("history", {"session": ctl.session.id, "before": 3}))[0] == 400


async def test_the_running_turns_log_keeps_one_event_per_run_of_text(make_runtime: Any) -> None:
    rt = await make_runtime()
    ctl = WebController(rt)
    tab = ctl.connect()
    ctl.task = asyncio.get_running_loop().create_future()  # type: ignore[assignment]  # a turn is running
    try:
        for ch in "streamed":
            ctl.broadcast({"type": "TextDelta", "text": ch})
        ctl.broadcast({"type": "ToolCallStreaming", "id": "t", "name": "bash"})
        ctl.broadcast({"type": "TextDelta", "text": "!"})
        assert ctl.turn_log == [
            {"type": "TextDelta", "text": "streamed"},
            {"type": "ToolCallStreaming", "id": "t", "name": "bash"},
            {"type": "TextDelta", "text": "!"},
        ]
        sent = [tab.queue.get_nowait() for _ in range(tab.queue.qsize())][1:]  # (after the Hello)
        assert [e["text"] for e in sent if e and e["type"] == "TextDelta"] == [*"streamed", "!"]  # untouched
    finally:
        assert ctl.task is not None
        ctl.task.cancel()
        ctl.task = None


async def test_the_page_ships_its_fonts(web: Any) -> None:
    """Every face the stylesheet names is served from bosun itself (font-src 'self'), with its license."""
    import re
    from importlib import resources

    _, _, c, _ = await web([])
    status, _, css = await c.raw("GET", "/app.css", {})
    assert status == 200
    urls = sorted(set(re.findall(r"url\((/fonts/[^)]+\.woff2)\)", css.decode())))
    assert len(urls) == 14
    for url in urls:
        status, head, body = await c.raw("GET", url, {})
        assert status == 200 and "content-type: font/woff2" in head.lower() and body[:4] == b"wOF2", url
        assert "font-src 'self'" in head
    assert (await c.raw("GET", "/fonts/../app.js", {}))[0] == 404  # an allowlist, not a directory
    assert (await c.raw("GET", "/fonts/OFL.txt", {}))[0] == 404  # packaged, not served
    static = resources.files("bosun.web").joinpath("static", "fonts")
    assert "SIL OPEN FONT LICENSE" in static.joinpath("OFL.txt").read_text()
    # Plex has no CJK glyphs: each stack names CJK faces before its generic family
    for var in ("--sans", "--serif", "--mono"):
        stack = re.search(rf"{var}: ([^;]+);", css.decode())
        assert stack and "var(--cjk-sans)" in stack.group(1), var
    assert '"PingFang SC"' in css.decode() and '"Noto Sans CJK SC"' in css.decode()


async def test_the_state_carries_what_the_domain_lens_shows(make_runtime: Any) -> None:
    from bosun.web.controller import WebController

    rt = await make_runtime(overrides={"pack": "finance"})
    st = WebController(rt).state()
    assert st["pack"]["description"] and "card" in st["pack"]["redact"]
    assert st["destination"]["pack_local"] is False  # finance has no local-model rule
    assert st["sandbox"] is None and st["ceiling"] is None
