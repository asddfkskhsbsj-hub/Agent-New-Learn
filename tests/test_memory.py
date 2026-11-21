import json

import pytest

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
