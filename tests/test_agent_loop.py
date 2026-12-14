"""The agent loop end to end with a scripted model: tool rounds, stop reasons, interrupts and repairs,
compaction, effort and mode changes, sub-agents."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import time
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel

from bosun.core import events as E
from bosun.core.agent import CONTINUE_AFTER_LIMIT, INTERRUPTED_CALL, TRUNCATED_CALL
from bosun.core.hooks import HookResult
from bosun.core.messages import blocks, validate_history
from bosun.llm.base import ContextOverflowError, ModelRequest, ProviderError
from bosun.llm.fake import FakeProvider, FakeTurn, text, tool
from bosun.tools.base import Tool, ToolResult
from bosun.tools.fs import (
    ReadFileInput,
)

from .conftest import Approvals, collect


class SleepIn(BaseModel):
    seconds: float = 0.2


class SlowRead(Tool):
    name = "slow_read"
    description = "test tool"
    Input = SleepIn
    read_only = True
    log: ClassVar[list[tuple[str, float]]] = []

    async def run(self, args, ctx):
        SlowRead.log.append(("start", time.monotonic()))
        await asyncio.sleep(args.seconds)
        SlowRead.log.append(("end", time.monotonic()))
        return ToolResult("slept", summary="slept")


async def _agent(make_runtime, script, approver=None, extra_tools=(), overrides=None):
    rt = await make_runtime(script, overrides=overrides)
    for t in extra_tools:
        rt.registry.add(t)
    session = rt.new_session()
    return rt, session, rt.agent_for(session, approver=approver)


async def test_parallel_read_only_tools_run_concurrently(make_runtime):
    SlowRead.log = []
    _, session, agent = await _agent(
        make_runtime,
        [[tool("slow_read"), tool("slow_read"), tool("slow_read")], [text("ok")]],
        extra_tools=[SlowRead()],
    )
    t0 = time.monotonic()
    evs = await collect(agent.run("go"))
    assert time.monotonic() - t0 < 0.5  # 3 x 0.2s in parallel, not 0.6s
    starts = [t for k, t in SlowRead.log if k == "start"]
    ends = [t for k, t in SlowRead.log if k == "end"]
    assert max(starts) < min(ends)
    assert isinstance(evs[-1], E.TurnEnded) and evs[-1].tool_calls == 3
    assert validate_history(session.window()) == []
    results = [b for b in blocks(session.window()[2]) if b["type"] == "tool_result"]
    assert len(results) == 3  # all results in ONE user message (keeps parallel calls working)


async def test_unknown_tool_and_invalid_input_are_reported_to_the_model(make_runtime):
    _, session, agent = await _agent(
        make_runtime, [[tool("nope"), tool("read_file", wrong=1)], [text("fine")]]
    )
    evs = await collect(agent.run("go"))
    finished = [e for e in evs if isinstance(e, E.ToolCallFinished)]
    assert all(e.is_error for e in finished)
    contents = [b["content"] for b in blocks(session.window()[2])]
    assert "Unknown tool 'nope'" in contents[0]
    assert "Invalid tool input" in contents[1] and "path" in contents[1]
    assert evs[-1].stop_reason == "end_turn"


async def test_refusal_never_runs_tools_and_appends_nothing(make_runtime):
    ran = []

    class Spy(SlowRead):
        name = "spy"

        async def run(self, args, ctx):
            ran.append(1)
            return ToolResult("x")

    script = [
        FakeTurn([text("partial"), tool("spy")], stop_reason="refusal", stop_details={"category": "cyber"})
    ]
    _, session, agent = await _agent(make_runtime, script, extra_tools=[Spy()])
    evs = await collect(agent.run("hmm"))
    assert not ran
    assert any(isinstance(e, E.Refusal) and e.category == "cyber" for e in evs)
    assert [m["role"] for m in session.window()] == ["user"]
    assert evs[-1].stop_reason == "refusal"


async def test_truncated_tool_call_is_not_executed(make_runtime):
    ran = []

    class Spy(SlowRead):
        name = "spy"

        async def run(self, args, ctx):
            ran.append(1)
            return ToolResult("x")

    script = [FakeTurn([tool("spy")], stop_reason="max_tokens"), [text("recovered")]]
    _, session, agent = await _agent(make_runtime, script, extra_tools=[Spy()])
    evs = await collect(agent.run("write a big file"))
    assert not ran
    result = blocks(session.window()[2])[0]
    assert result["is_error"] and result["content"] == TRUNCATED_CALL
    assert evs[-1].stop_reason == "end_turn" and evs[-1].text == "recovered"
    assert validate_history(session.window()) == []


async def test_max_tokens_text_gets_continuation_prompt(make_runtime):
    script = [FakeTurn([text("part one")], stop_reason="max_tokens"), [text(" part two")]]
    _, session, agent = await _agent(make_runtime, script)
    await collect(agent.run("long answer"))
    assert blocks(session.window()[2])[0]["text"] == CONTINUE_AFTER_LIMIT


async def test_pause_turn_resends_without_extra_user_message(make_runtime):
    provider = FakeProvider([FakeTurn([text("searching")], stop_reason="pause_turn"), [text("found it")]])
    rt = await make_runtime(provider=provider)
    session = rt.new_session()
    await collect(rt.agent_for(session).run("search the web"))
    assert [m["role"] for m in session.window()] == ["user", "assistant", "assistant"]
    assert provider.requests[1].messages[-1]["role"] == "assistant"


async def test_pre_fallback_tool_use_is_not_executed(make_runtime):
    ran = []

    class Spy(SlowRead):
        name = "spy"

        async def run(self, args, ctx):
            ran.append(args)
            return ToolResult("x")

    turn = [
        text("declined part"),
        tool("spy"),
        {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}},
        text("continuing"),
        tool("spy", seconds=0.01),
    ]
    _, session, agent = await _agent(make_runtime, [turn, [text("done")]], extra_tools=[Spy()])
    await collect(agent.run("go"))
    assert len(ran) == 1 and ran[0].seconds == 0.01
    stored = [b["type"] for b in blocks(session.window()[1])]
    assert stored == ["text", "fallback", "text", "tool_use"]
    assert validate_history(session.window()) == []


async def test_interrupt_during_tool_repairs_history(make_runtime):
    _, session, agent = await _agent(
        make_runtime, [[tool("slow_read", seconds=5)], [text("next")]], extra_tools=[SlowRead()]
    )

    async def run_and_cancel():
        task = asyncio.create_task(collect(agent.run("go")))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    await run_and_cancel()
    win = session.window()
    assert validate_history(win) == []
    assert "Interrupted" in blocks(win[-1])[0]["content"]
    await collect(agent.run("what happened?"))
    note = blocks(session.window()[3])[0]["text"]
    assert note.startswith("[The user interrupted your previous response")


async def test_a_consumer_that_stops_early_gets_the_history_repaired_before_close_returns(make_runtime):
    """Closing agent.run() (a cost cap, a frontend that stops reading) answers the pending tool call at
    once and inside the session lease, not later when the inner generator is garbage-collected."""
    rt, session, agent = await _agent(
        make_runtime, [[text("checking"), tool("glob", pattern="*")], [text("x")]]
    )
    async with contextlib.aclosing(agent.run("go")) as events:
        async for ev in events:
            if isinstance(ev, E.Usage):  # the model asked for a tool; stop before it runs
                break
    win = session.window()
    assert validate_history(win) == []
    assert blocks(win[-1])[0]["content"] == INTERRUPTED_CALL
    stored = rt.store.load(session.id)  # persisted, not only in memory
    assert blocks(stored.messages[-1])[0]["content"] == INTERRUPTED_CALL
    rt.store.acquire(session)  # and the lease was released after the repair, so this succeeds
    rt.store.release(session)


async def test_system_message_never_followed_by_user(make_runtime):
    script = [FakeTurn([], stop_reason="refusal"), [text("ok")]]
    _, session, agent = await _agent(make_runtime, script)
    agent.set_mode("plan")
    await collect(agent.run("first"))
    await collect(agent.run("second"))
    win = session.window()
    roles = [m["role"] for m in win]
    for a, b in itertools.pairwise(roles):
        assert not (a == "system" and b == "user")
    assert "(no response)" in str(win)
    assert validate_history(win) == []


async def test_plan_mode_blocks_writes_and_exit_plan_switches_mode(make_runtime, project):
    (project / "f.txt").write_text("a\n")
    script = [
        [tool("write_file", path="f.txt", content="b\n")],
        [tool("exit_plan_mode", plan="1. change f.txt")],
        [tool("read_file", path="f.txt")],
        [tool("write_file", path="f.txt", content="b\n")],
        [text("done")],
    ]
    approvals = Approvals("mode:accept-edits")
    _, session, agent = await _agent(make_runtime, script, approver=approvals)
    agent.set_mode("plan")
    evs = await collect(agent.run("plan it"))
    finished = [e for e in evs if isinstance(e, E.ToolCallFinished)]
    assert finished[0].is_error and "Plan mode" in str(session.window())
    assert agent.mode == "accept-edits"
    assert (project / "f.txt").read_text() == "b\n"
    assert [r.kind for r in approvals.requests] == ["plan"]  # the edit itself was auto-accepted
    assert any(isinstance(e, E.ModeChanged) and e.mode == "accept-edits" for e in evs)


async def test_denied_tool_gets_feedback(make_runtime, project):
    from bosun.core.permissions import ApprovalResponse

    async def deny(req):
        return ApprovalResponse("deny", feedback="use pytest -x instead")

    _, session, agent = await _agent(
        make_runtime, [[tool("bash", command="make test")], [text("ok")]], approver=deny
    )
    await collect(agent.run("test"))
    res = blocks(session.window()[2])[0]
    assert res["is_error"] and "use pytest -x instead" in res["content"]


async def test_headless_without_approver_denies_instead_of_hanging(make_runtime):
    _, session, agent = await _agent(make_runtime, [[tool("bash", command="make deploy")], [text("ok")]])
    await collect(agent.run("deploy"))
    assert "requires user approval" in blocks(session.window()[2])[0]["content"]


async def test_stop_hook_can_request_continuation(make_runtime):
    _, session, agent = await _agent(make_runtime, [[text("first answer")], [text("improved answer")]])
    calls = []

    def stop_hook(event, payload):
        calls.append(payload["stop_hook_active"])
        return HookResult(blocked=True, reason="run the tests first") if len(calls) == 1 else None

    agent.hooks.register("Stop", stop_hook)
    evs = await collect(agent.run("do it"))
    assert calls == [False, True]
    assert evs[-1].text == "improved answer"
    assert "run the tests first" in str(session.window())


async def test_max_turns_limit(make_runtime):
    script = [[tool("glob", pattern="*")] for _ in range(10)]
    _, _, agent = await _agent(make_runtime, script, overrides={"context": {"max_turns": 3}})
    evs = await collect(agent.run("loop"))
    assert evs[-1].stop_reason == "max_turns" and evs[-1].iterations == 3


async def test_provider_error_ends_turn_gracefully(make_runtime):
    _, _session, agent = await _agent(make_runtime, [FakeTurn([], error=ProviderError("boom"))])
    evs = await collect(agent.run("hi"))
    assert any(isinstance(e, E.Notice) and e.level == "error" for e in evs)
    assert evs[-1].stop_reason == "error"


async def test_server_compaction_replaces_window(make_runtime):
    script = [[text("x" * 4000)], [text("after compaction")]]
    rt = await make_runtime(script, overrides={"context": {"budget_tokens": 20_000, "compact_at": 0.15}})
    session = rt.new_session()
    agent = rt.agent_for(session)
    await collect(agent.run("first"))
    evs = await collect(agent.run("second"))
    assert any(isinstance(e, E.CompactionFinished) and e.ok and e.mode == "server" for e in evs)
    win = session.window()
    assert win[0]["role"] == "assistant" and blocks(win[0])[0]["type"] == "compaction"
    assert session.messages[0]["role"] == "user"  # full transcript kept on disk
    assert validate_history(win[1:]) == []
    provider: FakeProvider = rt.provider  # type: ignore[assignment]
    assert provider.requests[1].compaction == {
        "type": "summarize",
        "instructions": provider.requests[1].compaction["instructions"],
    }
    assert blocks(provider.requests[2].messages[0])[0]["type"] == "compaction"


async def test_client_compaction_fallback(make_runtime):
    script = [[text("y" * 4000)], [text("SUMMARY: did things")], [text("continuing")]]
    rt = await make_runtime(
        script, overrides={"context": {"budget_tokens": 20_000, "compact_at": 0.15, "compaction": "client"}}
    )
    session = rt.new_session()
    agent = rt.agent_for(session)
    await collect(agent.run("first"))
    await collect(agent.run("second"))
    win = session.window()
    assert (
        "<conversation-summary>" in blocks(win[0])[0]["text"]
        and "SUMMARY: did things" in blocks(win[0])[0]["text"]
    )
    assert session.kinds[session.active_from] == "summary"


async def test_memory_recall_is_injected_into_user_turn(make_runtime):
    rt = await make_runtime([[text("ok")]])
    await rt.services.memory.add("The deploy command is make ship.", scope="project", importance=4)
    session = rt.new_session()
    evs = await collect(rt.agent_for(session).run("how do I deploy this project?"))
    first = blocks(session.window()[0])
    assert first[0]["text"].startswith("<recalled-memories>") and "make ship" in first[0]["text"]
    assert any(isinstance(e, E.MemoryRecalled) for e in evs)
    # the same memory is not injected twice in one session
    rt.provider.push([text("ok")])
    await collect(rt.agent_for(session).run("deploy it again please"))
    assert "<recalled-memories>" not in str(blocks(session.window()[2])[0])


async def test_effort_change_uses_per_message_system_message(make_runtime):
    from bosun.llm.anthropic_provider import AnthropicProvider

    rt = await make_runtime(
        provider=AnthropicProvider(
            __import__("bosun.config", fromlist=["Settings"]).Settings(), client=object()
        )
    )
    agent = rt.agent_for(rt.new_session())
    assert agent.set_effort("high") == "high"
    assert agent._pending["effort"] == {"role": "system", "content": [], "output_config": {"effort": "high"}}
    assert agent.effort == "medium"  # top-level effort (and the prompt cache) untouched


async def test_subagent_is_read_only_and_reports_back(make_runtime, project):
    (project / "a.txt").write_text("hello\n")
    script = [
        [tool("task", description="inspect files", prompt="Read a.txt and report its contents.")],
        # sub-agent turns
        [
            tool("read_file", path="a.txt"),
            tool("bash", command="rm a.txt"),
            tool("write_file", path="b", content="x"),
        ],
        [text("a.txt contains 'hello'.")],
        # lead agent
        [text("The file says hello.")],
    ]
    rt, session, agent = await _agent(make_runtime, script)
    evs = await collect(agent.run("what's in a.txt?"))
    assert (project / "a.txt").exists() and not (project / "b").exists()
    sub = [e.event for e in evs if isinstance(e, E.SubagentEvent) and isinstance(e.event, E.ToolCallFinished)]
    assert [s.is_error for s in sub] == [False, True, True]
    task_result = blocks(session.window()[2])[0]["content"]
    assert task_result.startswith("a.txt contains 'hello'.") and "sub-agent finished" in task_result
    children = rt.db.query("SELECT id FROM sessions WHERE parent_id=?", (session.id,))
    assert len(children) == 1
    sub_req = rt.provider.requests[1]
    assert "research sub-agent" in sub_req.system[0]["text"]
    assert not {"task", "write_file", "edit_file", "todo_write"} & {t["name"] for t in sub_req.tools}


async def test_context_overflow_compacts_and_retries(make_runtime):
    from bosun.llm.base import ContextOverflowError

    script = [
        [text("long answer " * 50)],
        FakeTurn([], error=ContextOverflowError("prompt is too long")),
        [text("answered after compaction")],
    ]
    _rt, session, agent = await _agent(make_runtime, script)
    await collect(agent.run("first"))
    evs = await collect(agent.run("second"))
    assert any(isinstance(e, E.CompactionFinished) and e.ok for e in evs)
    assert evs[-1].text == "answered after compaction"
    assert blocks(session.window()[0])[0]["type"] == "compaction"


class _Exploding(Tool):
    name = "explode"
    description = "Permission check raises."
    Input = ReadFileInput

    def permission(self, args: Any, ctx: Any) -> Any:
        raise PermissionError("cannot read file")


async def test_failure_outside_tool_run_becomes_an_error_result(make_runtime: Any):
    rt = await make_runtime([[tool("explode", path="x")], [text("recovered")]])
    rt.registry.add(_Exploding())
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    events = await collect(agent.run("go"))
    assert events[-1].text == "recovered"
    result = agent.session.window()[2]["content"][0]
    assert result["is_error"] and "PermissionError" in result["content"]
    assert validate_history(agent.session.window()) == []


async def test_crash_mid_round_leaves_a_repairable_transcript(
    make_runtime: Any, monkeypatch: pytest.MonkeyPatch
):
    rt = await make_runtime([[tool("read_file", path="README.md")], [text("second turn ok")]])
    agent = rt.agent_for(rt.new_session(), approver=Approvals())

    async def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("executor bug")

    monkeypatch.setattr(agent.executor, "run_all", boom)
    with pytest.raises(RuntimeError):
        await collect(agent.run("first"))
    assert validate_history(agent.session.window()) == []  # dangling call answered on the way out
    monkeypatch.undo()
    events = await collect(agent.run("again"))
    assert events[-1].text == "second turn ok"


async def test_dangling_call_from_an_older_crash_is_answered_first(make_runtime: Any):
    fake = FakeProvider([[text("fine")]])
    rt = await make_runtime(provider=fake)
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    # Simulate a process that died after the model asked for a tool.
    rt.store.append(agent.session, {"role": "user", "content": [{"type": "text", "text": "old"}]})
    rt.store.append(
        agent.session,
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t9", "name": "bash", "input": {}}]},
    )
    await collect(agent.run("new message"))
    assert validate_history(agent.session.window()) == []
    sent = fake.requests[-1].messages
    assert sent[2]["content"][0]["tool_use_id"] == "t9"


async def test_large_multi_block_results_are_bounded(make_runtime: Any):
    class Big(Tool):
        name = "big"
        description = "Returns blocks."
        Input = ReadFileInput
        read_only = True

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}}
            return ToolResult(
                [{"type": "text", "text": "x" * 60_000}, img, {"type": "text", "text": "y" * 60_000}]
            )

    rt = await make_runtime([[tool("big", path="p")], [text("ok")]])
    rt.registry.add(Big())
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    await collect(agent.run("go"))
    content = agent.session.window()[2]["content"][0]["content"]
    assert sum(len(b.get("text", "")) for b in content) < 45_000
    assert any(b["type"] == "image" for b in content)


async def test_a_replaced_agent_no_longer_saves_mode_changes(make_runtime: Any) -> None:
    from bosun.ui.app import BosunApp

    rt = await make_runtime([])
    app = BosunApp.__new__(BosunApp)  # the session-switching part of the TUI, without a terminal
    app.rt = rt
    app.use_session(rt.new_session())
    a = app.agent
    app.use_session(rt.new_session())  # what /clear and /resume do
    app.agent.set_mode("bypass")
    assert a.session.state.get("permission_mode") == "default"
    assert app.agent.session.state["permission_mode"] == "bypass"
    assert rt.store.load(a.session.id).state.get("permission_mode") != "bypass"


class _Features:
    def __init__(self) -> None:
        self.message_effort, self.system_messages, self.compaction = True, True, False


async def test_effort_follows_a_switch_to_another_provider(make_runtime: Any) -> None:
    rt = await make_runtime([], overrides={"model": {"name": "claude-opus-5-5", "effort": "medium"}})
    agent = rt.agent_for(rt.new_session())
    features = agent.provider.features = _Features()  # type: ignore[attr-defined]
    agent.set_effort("high")
    assert agent.request().effort == "medium"  # Claude: the per-message marker carries "high"
    assert agent._pending["effort"]["output_config"] == {"effort": "high"}
    features.system_messages = False  # negotiated off: the provider drops markers...
    assert agent.request().effort == "high"  # ...so the effort travels top-level
    features.system_messages = True
    agent.set_model("deepseek-flash")
    assert agent.request().effort == "high"  # no marker support: top-level effort follows the change
    agent.set_effort("low")  # on a model without markers a marker is still queued...
    assert agent._pending["effort"]["output_config"] == {"effort": "low"}
    agent.set_model("claude-opus-5-5")  # ...so it overrides the older marker after switching back
    assert agent.current_effort == "low"


async def test_compaction_makes_the_per_message_effort_top_level(make_runtime: Any) -> None:
    rt = await make_runtime(
        [[text("hi")], [text("Summary.")]],
        overrides={"model": {"name": "claude-opus-5-5", "effort": "medium"}},
    )
    agent = rt.agent_for(rt.new_session())
    agent.provider.features = _Features()  # type: ignore[attr-defined]
    agent.settings.context.compaction = "client"
    agent.set_effort("max")
    await collect(agent.run("go"))
    await collect(agent.compact())  # the marker is in the summarized range now
    assert agent.request().effort == "max" and "effort_current" not in agent.session.state


class _FailingCompaction(FakeProvider):
    def __init__(self, script: list[Any]) -> None:
        super().__init__(script)
        self.compactions = 0

    async def stream(self, request: ModelRequest):  # type: ignore[override]
        if request.purpose == "compaction":
            self.compactions += 1
            raise ContextOverflowError("prompt is too long")
        async for ev in super().stream(request):
            yield ev


async def test_failed_auto_compaction_is_not_retried_every_round(make_runtime: Any) -> None:
    provider = _FailingCompaction([[tool("todo_write", todos=[])] for _ in range(4)] + [[text("done")]])
    rt = await make_runtime(provider=provider, overrides={"context": {"compaction": "client"}})
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    agent.context.should_compact = lambda: True  # type: ignore[method-assign]
    evs = await collect(agent.run("go"))
    assert sum(isinstance(e, E.CompactionStarted) for e in evs) == 1
    # Turn start: 2 attempts (full window, then clipped); no more for the rest of the turn.
    assert provider.compactions == 2
    assert validate_history(agent.session.window()) == []


async def test_overflowing_window_is_summarized_from_a_clipped_copy(make_runtime: Any) -> None:
    class Picky(FakeProvider):
        async def stream(self, request: ModelRequest):  # type: ignore[override]
            if request.purpose == "compaction" and "x" * 10_000 in json.dumps(request.messages):
                raise ContextOverflowError("prompt is too long")
            async for ev in super().stream(request):
                yield ev

    big = "x" * 50_000
    provider = Picky(
        [[tool("echo_big")], [text("first answer")], [text("Summary: big output seen.")], [text("ok")]]
    )

    class NoInput(BaseModel):
        pass

    class EchoBig(Tool):
        name, description, read_only = "echo_big", "test", True
        Input = NoInput

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            return ToolResult(big)

    rt = await make_runtime(
        provider=provider,
        overrides={"context": {"compaction": "client", "tool_result_max_chars": 1_000_000}},
    )
    rt.registry.add(EchoBig())
    agent = rt.agent_for(rt.new_session())
    await collect(agent.run("first"))
    res = await agent.context.compact(agent.request())
    assert res.ok, res.error
    assert "big output" in res.summary


async def test_mode_note_after_mid_turn_compaction_is_sent_in_the_same_turn(make_runtime: Any) -> None:
    rt = await make_runtime(
        [[tool("todo_write", todos=[])], [text("Summary.")], [text("done")]],
        overrides={"context": {"compaction": "client"}},
    )
    agent = rt.agent_for(rt.new_session(), approver=Approvals())
    agent.set_mode("plan")
    agent.context.should_compact = lambda: len(agent.session.messages) > 3  # type: ignore[method-assign]
    await collect(agent.run("go"))
    window = agent.session.window()
    assert any(m.get("role") == "system" and "Plan mode" in str(m.get("content")) for m in window)
    assert validate_history(window) == []


async def test_model_switch_updates_server_tools(make_runtime: Any) -> None:
    from bosun.llm.anthropic_provider import server_tool_definitions
    from bosun.models import get_model

    rt = await make_runtime([], overrides={"model": {"name": "deepseek-flash"}})
    agent = rt.agent_for(rt.new_session())
    assert agent.server_tools == []
    agent.set_model(
        "claude-opus-5-5", server_tools=server_tool_definitions(rt.settings, get_model("claude-opus-5-5"))
    )
    assert {t["name"] for t in agent.server_tools} == {"web_search", "web_fetch"}


async def test_user_shell_output_answers_a_dangling_round_first(make_runtime: Any) -> None:
    rt = await make_runtime([])
    agent = rt.agent_for(rt.new_session())
    agent._append({"role": "user", "content": [{"type": "text", "text": "go"}]})
    agent._append({"role": "assistant", "content": [tool("read_file", path="x")]})  # killed mid-round
    await agent.add_bash_output("git status", "clean")
    assert validate_history(agent.session.window()) == []


async def test_subagents_get_no_plan_mode_note_after_compaction(make_runtime: Any) -> None:
    rt = await make_runtime([[text("Summary.")]], overrides={"context": {"compaction": "client"}})
    child = rt._build_subagent(rt.new_session())
    child._append({"role": "user", "content": [{"type": "text", "text": "research"}]})
    child._append({"role": "assistant", "content": [{"type": "text", "text": "found"}]})
    await collect(child.compact())
    assert child._compaction_ok and "mode" not in child._pending


async def test_successful_compaction_lifts_the_back_off(make_runtime: Any) -> None:
    rt = await make_runtime(
        [[text("hi")], [text("Summary.")]], overrides={"context": {"compaction": "client"}}
    )
    agent = rt.agent_for(rt.new_session())
    await collect(agent.run("go"))
    agent._auto_compact_blocked = True
    await collect(agent.compact())
    assert agent._compaction_ok and not agent._auto_compact_blocked


async def test_summary_request_never_ends_in_user_system_user(make_runtime: Any) -> None:
    provider = FakeProvider([[text("hi")], [text("Summary.")]])
    rt = await make_runtime(provider=provider, overrides={"context": {"compaction": "client"}})
    agent = rt.agent_for(rt.new_session())
    await collect(agent.run("go"))
    agent._append({"role": "user", "content": [{"type": "text", "text": "next"}]})
    agent._append({"role": "system", "content": "The current date is now 2026-11-22."}, kind="meta")
    await collect(agent.compact())
    roles = [m["role"] for m in provider.requests[-1].messages[-3:]]
    assert roles == ["system", "assistant", "user"]


async def test_an_interrupt_after_a_complete_answer_quotes_nothing(make_runtime: Any) -> None:
    from bosun.llm.fake import text, tool

    rt = await make_runtime(
        [[text("I'll run the slow suite now."), tool("bash", command="sleep 30")], [text("ok")]],
        overrides={"permissions": {"allow": ["bash"]}},
    )
    agent = rt.agent_for(rt.new_session())

    async def consume() -> None:
        async for _ in agent.run("run the tests"):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(1.0)  # the bash call runs; the assistant's text is already in the transcript
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    async for _ in agent.run("what happened?"):
        pass
    notes = [
        b["text"]
        for m in agent.session.window()
        if m["role"] == "user" and isinstance(m["content"], list)
        for b in m["content"]
        if b.get("type") == "text" and "interrupted" in b["text"]
    ]
    assert notes == ["[The user interrupted your previous response.]"]


def test_summary_shrinking_clips_large_tool_inputs_too() -> None:
    from bosun.core.context import shrink_for_summary

    big = "x" * 50_000
    call = {"type": "tool_use", "id": "t1", "name": "write_file", "input": {"path": "a.py", "content": big}}
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "write it"},
        {"role": "assistant", "content": [{"type": "text", "text": "ok"}, call]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "done"}]},
    ]
    out = shrink_for_summary(msgs, limit=4000)  # type: ignore[arg-type]
    clipped = out[1]["content"][1]
    assert len(clipped["input"]["content"]) < 5000 and clipped["input"]["path"] == "a.py"
    assert clipped["id"] == "t1" and out[1]["content"][0] == {"type": "text", "text": "ok"}
    assert call["input"]["content"] == big  # the transcript itself is untouched
