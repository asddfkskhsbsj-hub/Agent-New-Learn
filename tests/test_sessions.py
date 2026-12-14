"""Sessions: persistence, resuming, ids, and the lease that keeps two writers apart."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from bosun.core.messages import user_message
from bosun.core.session import SessionConflict, SessionStore, transcript_markdown
from bosun.llm.fake import text, tool
from bosun.storage.db import Database
from bosun.tools.base import Tool, ToolResult

from .conftest import collect


def test_session_round_trip(tmp_path):
    db = Database(tmp_path / "s.db")
    store = SessionStore(db)
    s = store.create("/proj", "claude-opus-5-5")
    store.freeze_prompt(s, [{"type": "text", "text": "sys"}], [{"name": "t"}])
    store.append(s, {"role": "user", "content": [{"type": "text", "text": "Hello there, world"}]})
    store.append(s, {"role": "assistant", "content": [{"type": "text", "text": "hi"}]})
    s.state["todos"] = [{"content": "x", "status": "pending"}]
    store.save_state(s)
    loaded = store.load(s.id)
    assert loaded.messages == s.messages and loaded.system == s.system and loaded.state == s.state
    assert loaded.title == "Hello there, world"
    assert store.resolve(s.id[-4:]) == s.id and store.latest("/proj") == s.id
    assert "Hello there" in transcript_markdown(loaded)
    db.close()


async def test_resume_reuses_frozen_system_prompt(make_runtime, project):
    rt = await make_runtime([[text("one")], [text("two")]])
    s = rt.new_session()
    agent = rt.agent_for(s)
    await collect(agent.run("first"))
    frozen = json.dumps(s.system)
    (project / "AGENTS.md").write_text("New instructions that appeared later.")
    resumed = rt.load_session(s.id)
    agent2 = rt.agent_for(resumed)
    assert json.dumps(agent2.system) == frozen  # byte-identical prefix: cache hits + valid thinking
    await collect(agent2.run("second"))
    assert rt.provider.requests[-1].system == s.system


def test_colliding_session_ids_are_redrawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bosun.core.session as session_mod
    from bosun.storage.db import Database

    store = SessionStore(Database(tmp_path / "s.db"))
    ids = iter(["20261121-000000-abcd", "20261121-000000-abcd", "20261121-000000-ef01"])
    monkeypatch.setattr(session_mod, "new_session_id", lambda: next(ids))
    assert store.create("p", "m").id == "20261121-000000-abcd"
    assert store.create("p", "m").id == "20261121-000000-ef01"


async def test_explicit_flags_win_over_a_resumed_sessions_state(make_runtime: Any) -> None:
    import argparse

    from bosun.cli import _apply_flags_on_resume

    rt = await make_runtime([])
    session = rt.new_session()
    first = rt.agent_for(session)
    first.set_mode("bypass")
    first.detach()
    resumed = rt.agent_for(rt.store.load(session.id))
    assert resumed.mode == "bypass"  # the saved mode comes back...
    a = argparse.Namespace(model="deepseek-flash", permission_mode="plan", effort="max")
    _apply_flags_on_resume(rt, resumed, a)
    assert resumed.mode == "plan"  # ...unless the command line says otherwise
    assert resumed.session.model == "deepseek-flash" and resumed.current_effort == "max"


def test_second_writer_to_a_session_gets_a_clear_conflict(tmp_path: Path) -> None:
    db1, db2 = Database(tmp_path / "state.db"), Database(tmp_path / "state.db")
    try:
        a, b = SessionStore(db1), SessionStore(db2)
        s = a.create(str(tmp_path), "m")
        a.append(s, user_message("first"))
        s_other = b.load(s.id)  # another terminal resumes the same session
        b.append(s_other, user_message("from the other process"))
        with pytest.raises(SessionConflict, match="another bosun process"):
            a.append(s, user_message("stale writer"))
        assert len(s.messages) == 1  # the in-memory transcript is not ahead of the database
        assert "from the other process" in json.dumps(b.load(s.id).messages[-1])
    finally:
        db1.close()
        db2.close()


def _two_stores(tmp_path: Path) -> tuple[Database, Database, SessionStore, SessionStore]:
    d1, d2 = Database(tmp_path / "state.db"), Database(tmp_path / "state.db")
    return d1, d2, SessionStore(d1), SessionStore(d2)


def test_lease_excludes_a_second_writer_and_state_is_compare_and_swap(tmp_path: Path) -> None:
    from bosun.core.session import SessionBusy

    d1, d2, a, b = _two_stores(tmp_path)
    try:
        s = a.create(str(tmp_path), "m")
        a.append(s, user_message("first"))
        other = b.load(s.id)
        a.acquire(s)
        with pytest.raises(SessionBusy):
            b.acquire(other)  # refused before it can run anything
        with pytest.raises(SessionConflict):
            b.append(other, user_message("sneaking in"))  # and it can't write around the lease
        a.append(s, user_message("second"))
        s.state["x"] = 1
        a.save_state(s)
        a.release(s)
        with pytest.raises(SessionConflict):
            b.acquire(other)  # free now, but its copy is stale: resume again
        with pytest.raises(SessionConflict):
            b.save_state(other)  # a stale copy can't overwrite newer state
        fresh = b.load(s.id)
        b.acquire(fresh)
        fresh.state["y"] = 2
        b.save_state(fresh)
        b.release(fresh)
        assert b.load(s.id).state == {"x": 1, "y": 2}
    finally:
        d1.close()
        d2.close()


def test_lapsed_or_dead_owner_lease_can_be_taken_over(tmp_path: Path) -> None:
    import socket

    d1, d2, a, b = _two_stores(tmp_path)
    try:
        s = a.create(str(tmp_path), "m")
        d1.execute(
            "UPDATE sessions SET lease_owner=?, lease_until=? WHERE id=?", ("elsewhere|1|x", 0.0, s.id)
        )
        b.acquire(b.load(s.id))  # lapsed
        b.release(b.load(s.id))
        if os.name != "nt":
            # a process of this machine that no longer exists, lease still unexpired
            import subprocess

            p = subprocess.Popen([sys.executable, "-c", "pass"])
            p.wait()
            d1.execute(
                "UPDATE sessions SET lease_owner=?, lease_until=? WHERE id=?",
                (f"{socket.gethostname()}|{p.pid}|x", 9e12, s.id),
            )
            b.acquire(b.load(s.id))
    finally:
        d1.close()
        d2.close()


_HOLDER = """
import sys
from bosun.core.session import SessionStore
from bosun.storage.db import Database

db = Database(sys.argv[1])
store = SessionStore(db)
s = store.load(sys.argv[2])
store.acquire(s)
print("held", flush=True)
sys.stdin.readline()
store.release(s)
print("released", flush=True)
"""


def test_lease_across_two_real_processes(tmp_path: Path) -> None:
    import subprocess

    from bosun.core.session import SessionBusy

    db = Database(tmp_path / "state.db")
    try:
        store = SessionStore(db)
        s = store.create(str(tmp_path), "m")
        proc = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(tmp_path / "state.db"), s.id],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            assert proc.stdout.readline().strip() == "held"
            with pytest.raises(SessionBusy):
                store.acquire(store.load(s.id))
            proc.stdin.write("\n")
            proc.stdin.flush()
            assert proc.stdout.readline().strip() == "released"
            store.acquire(store.load(s.id))
        finally:
            proc.kill()
            proc.wait()
    finally:
        db.close()


async def collect_events(gen: Any) -> list[Any]:
    return [ev async for ev in gen]


async def test_second_process_runs_no_tool_while_a_turn_is_in_progress(make_runtime: Any) -> None:

    from bosun.core.session import SessionBusy
    from bosun.tools.base import ToolResult

    class _In(BaseModel):
        pass

    started, release = asyncio.Event(), asyncio.Event()
    side_effects: list[str] = []

    class Slow(Tool):
        name, description, read_only = "slow", "test", True
        Input = _In

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            side_effects.append("A")
            started.set()
            await release.wait()
            return ToolResult("done")

    class Effect(Tool):
        name, description, read_only = "effect", "test", True
        Input = _In

        async def run(self, args: Any, ctx: Any) -> ToolResult:
            side_effects.append("B")
            return ToolResult("done")

    rt_a = await make_runtime([[tool("slow")], [text("ok")]])
    rt_b = await make_runtime([[tool("effect")], [text("ok")]])  # same state.db, its own connection
    rt_a.registry.add(Slow())
    rt_b.registry.add(Effect())
    agent_a = rt_a.agent_for(rt_a.new_session())
    turn = asyncio.create_task(collect_events(agent_a.run("go")))
    await asyncio.wait_for(started.wait(), 10)
    agent_b = rt_b.agent_for(rt_b.load_session(agent_a.session.id))
    with pytest.raises(SessionBusy):
        await collect_events(agent_b.run("me too"))
    release.set()
    await asyncio.wait_for(turn, 10)
    assert side_effects == ["A"]  # B ran nothing
    # after A's turn, B's copy is stale (A appended): it is told to resume rather than carry on
    with pytest.raises(SessionConflict):
        await collect_events(agent_b.run("me too"))
    agent_b2 = rt_b.agent_for(rt_b.load_session(agent_a.session.id))
    await collect_events(agent_b2.run("now"))
    assert side_effects == ["A", "B"]
