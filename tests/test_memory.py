"""Long-term memory: storing, scoping, recall, extraction and its failure modes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from rein.core.messages import user_message
from rein.llm.fake import FakeProvider, text
from rein.memory.store import MemoryStore
from rein.rag.embeddings import HashEmbedder
from rein.storage.db import Database


@pytest.fixture
def db():
    d = Database(":memory:")
    yield d
    d.close()


async def test_add_dedupe_update_delete(db):
    mem = MemoryStore(db, "/p1", HashEmbedder())
    mid, created = await mem.add("Use pnpm instead of npm in this repo.", kind="preference")
    assert created
    mid2, created2 = await mem.add("use pnpm instead of npm in this repo", kind="preference")
    assert (mid2, created2) == (mid, False)
    assert mem.update(mid, importance=5)
    assert mem.list()[0].importance == 5
    assert mem.delete(mid) and mem.list() == []


async def test_scopes_are_isolated(db):
    a, b = MemoryStore(db, "/projA"), MemoryStore(db, "/projB")
    await a.add("Project A uses Postgres 16.", scope="project")
    await a.add("The user prefers terse answers.", scope="user")
    assert {m.content for m in b.list()} == {"The user prefers terse answers."}
    assert len(a.list()) == 2
    pid = next(m.id for m in a.list() if m.scope == "project")
    assert not b.delete(pid)  # another project can't touch it


async def test_refuses_secrets(db):
    mem = MemoryStore(db, "/p")
    with pytest.raises(ValueError):
        await mem.add("The API key is sk-ant-api03-abcdefghijklmnopqrstuvwxyz")


async def test_search_recall_and_core(db):
    mem = MemoryStore(db, "/p", HashEmbedder())
    await mem.add("Integration tests need DOCKER_HOST set.", kind="procedure", importance=4)
    await mem.add("The billing service is written in Go.", importance=2)
    await mem.add("Always run make lint before committing.", kind="procedure", pinned=True)
    hits = await mem.search("how do I run the integration tests?", 2)
    assert "DOCKER_HOST" in hits[0][0].content
    recalled = await mem.recall("integration tests docker", k=3, already=set())
    assert any("DOCKER_HOST" in m.content for m in recalled)
    again = await mem.recall("integration tests docker", k=3, already={m.id for m in recalled})
    assert all(m.id not in {r.id for r in recalled} for m in again)
    core = mem.core()
    assert any("make lint" in c for c in core) and any("DOCKER_HOST" in c for c in core)
    assert not any("written in Go" in c for c in core)


async def test_extraction_applies_operations(db):
    mem = MemoryStore(db, "/p")
    old_id, _ = await mem.add("Deploys happen on Fridays.", importance=3)
    ops = {
        "operations": [
            {
                "op": "add",
                "id": None,
                "content": "The user wants commit messages in English.",
                "kind": "preference",
                "scope": "user",
                "importance": 4,
            },
            {
                "op": "update",
                "id": old_id,
                "content": "Deploys happen on Thursdays (changed in November).",
                "kind": "fact",
                "scope": "project",
                "importance": 3,
            },
            {"op": "delete", "id": 999, "content": "", "kind": "fact", "scope": "project", "importance": 1},
        ]
    }
    provider = FakeProvider([[text(json.dumps(ops))]])
    convo = [
        {
            "role": "user",
            "content": [{"type": "text", "text": "Please write commit messages in English. " * 5}],
        },
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Noted. Also, deploys moved to Thursdays. " * 5}],
        },
    ]
    changes = await mem.extract(provider, "claude-haiku-5-5", convo, "sess1")
    assert len(changes) == 2  # the delete targeted a memory it was never shown -> ignored
    contents = {m.content for m in mem.list()}
    assert "The user wants commit messages in English." in contents
    assert "Deploys happen on Thursdays (changed in November)." in contents
    req = provider.requests[0]
    assert req.output_schema is not None and req.output_schema["additionalProperties"] is False
    assert "Deploys happen on Fridays" in req.messages[0]["content"][0]["text"]  # related memories were shown


def test_memory_operations_tolerate_code_fences() -> None:
    from rein.memory.store import _operations

    assert _operations('```json\n{"operations": [{"op": "add"}]}\n```') == [{"op": "add"}]
    assert _operations("[1, 2]") is None and _operations("nope") is None


async def test_memory_update_refuses_secrets() -> None:
    from rein.memory.store import MemoryStore

    db = Database(":memory:")
    try:
        mem = MemoryStore(db, "/p")
        mid, _ = await mem.add("The deploy script lives in ops/deploy.sh.")
        with pytest.raises(ValueError, match="secret"):
            mem.update(mid, content="deploy token is ghp_abcdefghijklmnopqrstuvwxyz0123")
        with pytest.raises(ValueError):
            mem.update(mid, content="   ")
        assert mem.list()[0].content == "The deploy script lives in ops/deploy.sh."
    finally:
        db.close()


async def test_failed_memory_extraction_keeps_the_cursor(make_runtime: Any) -> None:
    rt = await make_runtime([])
    if rt.services.memory is None:
        pytest.skip("memory disabled")
    s = rt.new_session()
    rt.store.append(s, user_message("hello " * 50))
    calls: list[int] = []

    async def boom(provider: Any, model: str, msgs: list[Any], sid: str) -> list[str]:
        calls.append(len(msgs))
        raise RuntimeError("provider down")

    rt.services.memory.extract = boom  # type: ignore[method-assign]
    assert await rt.extract_memories(s) == []
    assert int(s.state.get("memory_cursor", 0)) == 0  # nothing was processed: retry from the start

    async def ok(provider: Any, model: str, msgs: list[Any], sid: str) -> list[str]:
        calls.append(len(msgs))
        return ["+ #1 x"]

    rt.services.memory.extract = ok  # type: ignore[method-assign]
    assert await rt.extract_memories(s) == ["+ #1 x"]
    assert calls == [1, 1] and s.state["memory_cursor"] == len(s.messages)


async def test_overlapping_memory_extractions_run_once(make_runtime: Any) -> None:
    rt = await make_runtime([])
    if rt.services.memory is None:
        pytest.skip("memory disabled")
    s = rt.new_session()
    rt.store.append(s, user_message("hello " * 50))
    gate = asyncio.Event()
    calls = 0

    async def slow(provider: Any, model: str, msgs: list[Any], sid: str) -> list[str]:
        nonlocal calls
        calls += 1
        await gate.wait()
        return []

    rt.services.memory.extract = slow  # type: ignore[method-assign]
    first = asyncio.create_task(rt.extract_memories(s))
    await asyncio.sleep(0)
    assert await rt.extract_memories(s) == []  # skipped while the first is in flight
    gate.set()
    await first
    assert calls == 1


async def test_chinese_memories_are_recalled_and_merged(db) -> None:
    mem = MemoryStore(db, "/p")  # keywords only: no embedder
    mid, _ = await mem.add("部署脚本在 ops/deploy.sh，周五不要部署。", kind="procedure")
    await mem.add("用户喜欢简短的回答。", kind="preference", scope="user")
    hits = await mem.search("部署脚本在哪里", 2)
    assert hits and hits[0][0].id == mid
    assert (await mem.add("部署脚本在 ops/deploy.sh，周五不要部署", kind="procedure"))[1] is False  # merged


async def test_memories_stored_before_cjk_support_become_searchable(tmp_path) -> None:
    from rein.storage.db import MIGRATIONS

    old = Database(tmp_path / "state.db", migrations=MIGRATIONS[:3])  # the store as earlier versions left it
    old.execute(
        "INSERT INTO memories(scope, project, kind, content, importance, created_at, updated_at)"
        " VALUES ('project', '/p', 'fact', '账单服务用 Go 编写。', 3, 0, 0)"
    )
    old.close()
    db = Database(tmp_path / "state.db")
    try:
        mem = MemoryStore(db, "/p")
        assert [m.content for m, _ in await mem.search("账单服务", 3)] == ["账单服务用 Go 编写。"]
        mid = mem.list()[0].id
        assert mem.update(mid, content="账单服务用 Rust 编写。")  # the triggers keep the index in step
        assert [m.content for m, _ in await mem.search("Rust 账单", 3)] == ["账单服务用 Rust 编写。"]
        assert mem.delete(mid) and await mem.search("账单服务", 3) == []
    finally:
        db.close()
