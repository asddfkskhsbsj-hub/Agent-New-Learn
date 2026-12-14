"""Long-term memory: storing, scoping, recall, extraction and its failure modes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from bosun.core.messages import user_message
from bosun.llm.fake import FakeProvider, text
from bosun.memory.store import MemoryStore
from bosun.rag.embeddings import HashEmbedder
from bosun.storage.db import Database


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


SECRETS = [
    "The API key is sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
    "The staging DB password is hunter2xyz",  # stated in prose: no "password=" for a regex to find
    "the password is Summer2024!",
    "The PIN is 482913.",
    "数据库密码是 Tr0ub4dor&3",
    "API key: AbCdEf1234567890xyz",
    "Connect with postgres://app:s3cretpass@db.internal:5432/app",
    "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOP",
    "Google key AIzaSyA1234567890abcdefghijklmnopqrstuv",
    "Stripe uses sk_live_abcdefghijklmnop1234",
    "Session token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "Use token aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1 for staging",  # random-looking, in no known format
]
ORDINARY = [
    "The deploy token is stored in Vault under secret/deploy.",
    "密码存放在保险库里，不要写进代码。",
    "The API key is in 1Password.",
    "Token budget is 200000 per day.",
    "password reset emails go through SendGrid.",
    "Commit 3f9a1c2e4b5d6f7081920a1b2c3d4e5f60718293 introduced the regression.",
    "Request id 123e4567-e89b-12d3-a456-426614174000 failed.",
    "Use MemoryStoreSearchResult and KnowledgeBaseIndexReport types.",
    "Set TEST_DATABASE_URL_FOR_CI_RUNS in the workflow.",
    "The model is claude-opus-5-5 with effort high.",
]


@pytest.mark.parametrize("content", SECRETS)
async def test_secrets_are_refused_on_every_write(db, content: str) -> None:
    mem = MemoryStore(db, "/p")
    with pytest.raises(ValueError, match="secret"):
        await mem.add(content)
    mid, _ = await mem.add("The deploy script lives in ops/deploy.sh.")
    with pytest.raises(ValueError, match="secret"):
        mem.update(mid, content=content)
    assert [m.content for m in mem.list()] == ["The deploy script lives in ops/deploy.sh."]


@pytest.mark.parametrize("content", SECRETS)
def test_masked_text_holds_no_secret_and_keeps_its_prose(content: str) -> None:
    from bosun.memory.guard import MASK, SecretGuard

    guard = SecretGuard()
    masked = guard.mask(f"Before. {content}, after.")
    assert MASK in masked and guard.find(masked) == []  # (so a masked summary can be stored)
    assert masked.startswith("Before. ") and masked.endswith(", after.")


def test_the_secret_check_is_linear() -> None:
    import time

    from bosun.memory.guard import SecretGuard

    guard = SecretGuard(lambda: {"abcdefgh12345"})
    for sample in ("token " * 50_000, "aB3" * 100_000, "pass is " * 40_000, "密码" * 100_000, "x=" * 150_000):
        t0 = time.perf_counter()
        guard.mask(sample)
        assert time.perf_counter() - t0 < 3, sample[:20]


@pytest.mark.parametrize("content", ORDINARY)
async def test_ordinary_facts_are_kept(db, content: str) -> None:
    mem = MemoryStore(db, "/p")
    await mem.add(content)
    assert [m.content for m in mem.list()] == [content]


async def test_the_values_bosun_holds_are_refused_in_any_form(db) -> None:
    from bosun.memory.guard import SecretGuard

    mem = MemoryStore(db, "/p", guard=SecretGuard(lambda: {"plainlowercasevalue", "true"}))
    with pytest.raises(ValueError, match="secret"):
        await mem.add("Remember plainlowercasevalue for the staging bucket.")  # no shape gives it away
    await mem.add("Feature flags default to true.")  # values shorter than 8 characters are not matched


async def test_the_runtime_refuses_its_own_keys(make_runtime: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACME_SERVICE_TOKEN", "plainlowercasevalue")
    rt = await make_runtime([])
    if rt.services.memory is None:
        pytest.skip("memory disabled")
    with pytest.raises(ValueError, match="secret"):
        await rt.services.memory.add("The ACME bucket uses plainlowercasevalue.")


async def test_secrets_already_stored_are_masked_in_place_and_never_read_back(db) -> None:
    db.execute(  # what an earlier version could store
        "INSERT INTO memories(scope, project, kind, content, importance, pinned, created_at, updated_at, embedding)"
        " VALUES ('project', '/p', 'fact', 'The staging DB password is hunter2xyz', 5, 1, 0, 0, x'00')"
    )
    mem = MemoryStore(db, "/p")
    row = db.one("SELECT content, embedding FROM memories")
    assert "hunter2xyz" not in row["content"] and row["embedding"] is None  # gone at rest, and its vector
    assert db.query("SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'hunter2xyz'") == []
    assert "[secret withheld]" in mem.list()[0].content and "hunter2xyz" not in " ".join(mem.core())


async def test_episodes_keep_the_summary_without_its_secrets(db) -> None:
    mem = MemoryStore(db, "/p")
    await mem.add_episode(
        "Fixed the deploy; the staging DB password is hunter2xyz, rotated afterwards.", "s1"
    )
    (ep,) = mem.list(kind="episode")
    assert "Fixed the deploy" in ep.content and "hunter2xyz" not in ep.content


async def test_the_extractor_never_sees_a_secret_and_cannot_store_one(db) -> None:
    mem = MemoryStore(db, "/p")
    ops = {
        "operations": [
            {
                "op": "add",
                "id": None,
                "content": "The staging DB password is hunter2xyz",
                "kind": "fact",
                "scope": "project",
                "importance": 5,
            },
            {
                "op": "add",
                "id": None,
                "content": "Staging runs on db.internal.",
                "kind": "fact",
                "scope": "project",
                "importance": 3,
            },
        ]
    }
    provider = FakeProvider([[text(json.dumps(ops))]])
    convo = [
        {
            "role": "user",
            "content": [{"type": "text", "text": "The staging DB password is hunter2xyz. " * 6}],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Connecting to staging now. " * 6},
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "bash",
                    "input": {"command": "PGPASSWORD=hunter2xyz psql -h db.internal"},
                },
            ],
        },
    ]
    changes = await mem.extract(provider, "claude-haiku-5-5", convo, "s1")
    sent = provider.requests[0].messages[0]["content"][0]["text"]
    assert "hunter2xyz" not in sent and "[secret withheld]" in sent
    assert [m.content for m in mem.list()] == ["Staging runs on db.internal."] and len(changes) == 1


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


ADD = {"op": "add", "id": None, "content": "x", "kind": "fact", "scope": "project", "importance": 3}


def test_memory_operations_tolerate_code_fences() -> None:
    from bosun.memory.store import _operations

    assert _operations(f"```json\n{json.dumps({'operations': [ADD]})}\n```") == [ADD]
    assert _operations('{"operations": []}') == []  # (a review that found nothing to keep)
    assert _operations("[1, 2]") is None and _operations("nope") is None


@pytest.mark.parametrize(
    "answer",
    [
        {},  # no operations at all is not "nothing to keep"
        {"ops": [ADD]},
        {"operations": "add"},
        {"operations": [ADD, "add"]},  # one entry that isn't an operation spoils the answer
        {"operations": [{**ADD, "op": "merge"}]},
        {"operations": [{**ADD, "kind": "secret"}]},
        {"operations": [{**ADD, "importance": "high"}]},
        {"operations": [{**ADD, "op": "update", "id": None}]},  # an update names what it updates
        {"operations": [{k: v for k, v in ADD.items() if k != "scope"}]},
    ],
)
async def test_an_answer_not_shaped_like_the_schema_is_unusable(db, answer: dict[str, Any]) -> None:
    from bosun.memory.store import ExtractionError

    mem = MemoryStore(db, "/p")
    convo = [{"role": "user", "content": [{"type": "text", "text": "Please remember my preferences. " * 8}]}]
    with pytest.raises(ExtractionError):
        await mem.extract(FakeProvider([[text(json.dumps(answer))]]), "m", convo, "s1")
    assert mem.list() == []


async def test_memory_update_refuses_an_empty_memory(db) -> None:
    mem = MemoryStore(db, "/p")
    mid, _ = await mem.add("The deploy script lives in ops/deploy.sh.")
    with pytest.raises(ValueError):
        mem.update(mid, content="   ")
    assert mem.list()[0].content == "The deploy script lives in ops/deploy.sh."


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
    from bosun.storage.db import MIGRATIONS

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


class Spy(HashEmbedder):
    """A hash embedder that records what it was given, and can be made to fail."""

    def __init__(self, dim: int = 768) -> None:
        super().__init__(dim)
        self.seen: list[str] = []
        self.fail = False

    async def embed(self, texts: list[str], kind: Any) -> Any:
        if self.fail:
            raise RuntimeError("embedding service down")
        self.seen += texts
        return await super().embed(texts, kind)


async def test_vectors_of_another_model_are_never_compared_and_are_replaced(db) -> None:
    old = MemoryStore(db, "/p", HashEmbedder(768))
    await old.add("Integration tests need DOCKER_HOST set.", kind="procedure")
    new = MemoryStore(db, "/p", HashEmbedder(384))  # the configured model changed
    await new.add("The billing service is written in Go.")  # now both sizes are stored
    hits = await new.search("how do integration tests find docker?", 2)  # (np.stack failed on mixed sizes)
    assert hits[0][0].content == "Integration tests need DOCKER_HOST set."
    models = {r["embedding_model"] for r in db.query("SELECT embedding_model FROM memories")}
    assert models == {"hash:384"}  # the old vector was replaced, not mixed in


async def test_new_content_never_keeps_the_old_contents_vector(db) -> None:
    spy = Spy()
    mem = MemoryStore(db, "/p", spy)
    mid, _ = await mem.add("Deploys happen on Fridays.")
    spy.fail = True
    assert mem.update(mid, content="Deploys happen on Thursdays.", embedding=await mem._embed("x"))
    row = db.one("SELECT embedding, embedding_model FROM memories WHERE id=?", (mid,))
    assert row["embedding"] is None and row["embedding_model"] is None
    spy.fail = False
    assert (await mem.search("when do deploys happen", 1))[0][0].content == "Deploys happen on Thursdays."
    assert db.one("SELECT embedding FROM memories WHERE id=?", (mid,))["embedding"] is not None  # re-embedded


async def test_a_refused_update_never_reaches_the_embedding_service(db) -> None:
    spy = Spy()
    mem = MemoryStore(db, "/p", spy)
    mid, _ = await mem.add("Staging runs on db.internal.")
    ops = {
        "operations": [
            {
                "op": "update",
                "id": mid,
                "content": "The staging DB password is hunter2xyz",
                "kind": "fact",
                "scope": "project",
                "importance": 3,
            }
        ]
    }
    convo = [
        {"role": "user", "content": [{"type": "text", "text": "Notes about the staging database. " * 8}]}
    ]
    assert await mem.extract(FakeProvider([[text(json.dumps(ops))]]), "m", convo, "s1") == []
    assert not any("hunter2xyz" in t for t in spy.seen)
    assert mem.list()[0].content == "Staging runs on db.internal."


async def test_an_unusable_extractor_answer_keeps_the_turns_for_a_retry(db) -> None:
    from bosun.memory.store import ExtractionError

    mem = MemoryStore(db, "/p")
    convo = [{"role": "user", "content": [{"type": "text", "text": "Please remember my preferences. " * 8}]}]
    with pytest.raises(ExtractionError):
        await mem.extract(FakeProvider([[text("I could not decide.")]]), "m", convo, "s1")


async def test_turns_are_retried_after_unusable_answers_then_skipped(make_runtime: Any) -> None:
    from bosun.memory.store import ExtractionError
    from bosun.runtime import MAX_BAD_EXTRACTIONS

    rt = await make_runtime([])
    if rt.services.memory is None:
        pytest.skip("memory disabled")
    s = rt.new_session()
    rt.store.append(s, user_message("hello " * 50))

    async def unusable(provider: Any, model: str, msgs: list[Any], sid: str) -> list[str]:
        raise ExtractionError("not JSON")

    rt.services.memory.extract = unusable  # type: ignore[method-assign]
    for _ in range(MAX_BAD_EXTRACTIONS - 1):
        assert await rt.extract_memories(s) == []
        assert int(s.state.get("memory_cursor", 0)) == 0  # kept: the same turns are tried again
    assert await rt.extract_memories(s) == []
    assert s.state["memory_cursor"] == len(s.messages) and "memory_failures" not in s.state  # skipped


# ---------------------------------------------------------------------------- a pack's data in memory


def _healthcare_redact(text: str) -> str:
    from bosun.redact import Redactor

    from .conftest import builtin_packs

    spec = builtin_packs()["healthcare"].spec
    r = Redactor(spec.redact, [(x.name, x.regex) for x in spec.redact_patterns])
    return r.text(text)[0]


async def test_what_the_pack_redacts_is_never_stored_or_read_back(db) -> None:
    mem = MemoryStore(db, "/clinic", redact=_healthcare_redact, user_scope=False)
    mid, _ = await mem.add("Patient: Jane Doe, MRN: A1234567, prefers morning calls", scope="user")
    (m,) = mem.list()
    assert m.id == mid and m.scope == "project"  # this pack's memories stay in its project
    assert "Jane Doe" not in m.content and "A1234567" not in m.content and "morning calls" in m.content
    raw = db.query("SELECT content FROM memories WHERE id=?", (mid,))[0]["content"]
    assert "Jane Doe" not in raw  # at rest too
    await mem.add_episode("Reviewed Mrs. Roe's discharge on 2026-11-02.", "s1")
    assert all(
        "Roe" not in r["content"] and "2026-11-02" not in r["content"]
        for r in db.query("SELECT content FROM memories")
    )
    # A row stored before (by an older version, or without the pack) is redacted when read back.
    db.execute(
        "INSERT INTO memories(scope, project, kind, content, importance, pinned, created_at, updated_at)"
        " VALUES ('project', '/clinic', 'fact', 'Patient: Mary Major', 5, 0, 0, 0)"
    )
    assert all("Mary Major" not in line for line in mem.core())
    assert all("Mary Major" not in x.content for x in mem.list())


async def test_the_extractor_stores_a_patient_neither_user_wide_nor_named(db) -> None:
    mem = MemoryStore(db, "/clinic", redact=_healthcare_redact, user_scope=False)
    ops = {
        "operations": [
            {"op": "add", "id": None, "content": "Patient: Jane Doe has asthma", "kind": "fact",
             "scope": "user", "importance": 5}
        ]
    }  # fmt: skip
    provider = FakeProvider([[text(json.dumps(ops))]])
    convo = [user_message("Patient: Jane Doe, asthma review. " * 10)]
    await mem.extract(provider, "m", convo, "s1")
    assert "Jane Doe" not in json.dumps(provider.requests[0].messages)  # the extractor never read the name
    (m,) = mem.list()
    assert m.scope == "project" and "Jane Doe" not in m.content


async def test_a_patient_from_a_healthcare_project_never_reaches_another_project(tmp_path) -> None:
    from bosun.runtime import Runtime

    clinic, other = tmp_path / "clinic", tmp_path / "other"
    for d in (clinic, other):
        (d / ".git").mkdir(parents=True)
    rt = await Runtime.create(
        cwd=clinic, provider=FakeProvider([]), overrides={"pack": "healthcare"}, persist=True, start_mcp=False
    )
    try:
        assert rt.services.memory is not None
        await rt.services.memory.add("Patient: Jane Doe prefers phone calls", scope="user", importance=5)
    finally:
        await rt.aclose()
        rt.db.close()
    rt2 = await Runtime.create(cwd=other, provider=FakeProvider([]), persist=True, start_mcp=False)
    try:
        assert rt2.services.memory is not None
        assert rt2.services.memory.list() == []  # not user-wide, so not visible here at all
        assert await rt2.services.memory.search("Jane Doe phone calls") == []
        assert "Jane Doe" not in json.dumps(rt2.system_prompt(rt2.new_session().model))
    finally:
        await rt2.aclose()
        rt2.db.close()


async def test_user_wide_memories_from_earlier_versions_fail_closed(tmp_path) -> None:
    from bosun.storage.db import MIGRATIONS

    path = tmp_path / "state.db"
    old = Database(path, MIGRATIONS[:4])  # the schema before memories knew about local-only packs
    for sid, project in (("s-clinic", "/clinic"), ("s-other", "/other")):
        old.execute(
            "INSERT INTO sessions(id, project, created_at, updated_at) VALUES (?, ?, 0, 0)", (sid, project)
        )
    rows = [
        ("Patient: Jane Doe has asthma", "s-clinic"),  # extracted user-wide in a healthcare chat
        ("Prefers short answers", "s-other"),
        ("Mary Major's MRN is A1234567", "s-gone"),  # its chat no longer exists: provenance unknown
        ("Uses British spelling", None),  # added by hand in the memory panel
    ]
    for content, sid in rows:
        old.execute(
            "INSERT INTO memories(scope, project, kind, content, source_session, created_at, updated_at)"
            " VALUES ('user', NULL, 'fact', ?, ?, 0, 0)",
            (content, sid),
        )
    old.close()

    db = Database(path)  # upgraded
    try:
        embedded: list[str] = []

        class Recording(HashEmbedder):
            async def embed(self, texts: list[str], kind: str = "document") -> list[Any]:
                if kind == "document":  # stored memories (a query is the caller's own text)
                    embedded.extend(texts)
                return await super().embed(texts, kind)

        other = MemoryStore(db, "/other", Recording())  # a project with no pack, and a remote embedder
        seen = " ".join(m.content for m in other.list()) + " ".join(other.core())
        found = await other.search("Jane Doe asthma MRN", 10)
        assert (
            "Jane Doe" not in seen
            and "Mary Major" not in seen
            and not any("Jane" in m.content for m, _ in found)
        )
        assert "Prefers short answers" in seen and "British spelling" in seen
        assert all("Jane" not in t and "Mary" not in t for t in embedded)  # nor sent to the embedder

        clinic = MemoryStore(db, "/clinic", HashEmbedder(), redact=_healthcare_redact, user_scope=False)
        (mine,) = clinic.list()  # only its own, now project-scoped and redacted in place
        assert mine.scope == "project" and "Jane Doe" not in mine.content
        stored = db.query("SELECT content FROM memories WHERE id=?", (mine.id,))[0]["content"]
        assert "Jane Doe" not in stored
        assert (
            db.query("SELECT scope FROM memories WHERE content LIKE 'Mary Major%'")[0]["scope"]
            == "quarantine"
        )
    finally:
        db.close()
