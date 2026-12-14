"""The knowledge base: chunking, indexing, search, and what it never indexes."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest

from bosun.config import RagConfig, Settings
from bosun.core.permissions import PermissionEngine
from bosun.core.session import Session
from bosun.rag.chunking import chunk_document
from bosun.rag.embeddings import HashEmbedder
from bosun.rag.knowledge import KnowledgeBase
from bosun.tools.base import FileTracker, Services, ToolContext
from bosun.tools.knowledge import KnowledgeSearch, KnowledgeSearchInput

from .conftest import POSIX

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "knowledge"


def test_markdown_chunks_keep_heading_path_and_lines():
    text = "# Guide\nintro\n\n## Install\nstep one\n\nstep two\n\n## Usage\nrun it\n"
    chunks = chunk_document(Path("g.md"), text, target_tokens=400)
    headings = [c.heading for c in chunks]
    assert headings == ["Guide", "Guide > Install", "Guide > Usage"]
    install = chunks[1]
    assert install.start_line == 4 and "step two" in install.text
    assert text.splitlines()[install.start_line - 1] == "## Install"


def test_code_chunks_split_at_definitions():
    src = "import os\n\n" + "\n".join(f"def f{i}():\n" + "    x = 1\n" * 60 for i in range(4))
    chunks = chunk_document(Path("m.py"), src, target_tokens=200)
    assert len(chunks) >= 3
    assert all(c.text.lstrip().startswith(("def ", "import")) for c in chunks)
    assert chunks[1].heading.startswith("def f")


CJK_DOCS = {
    "zh.md": "# 重试策略\n\n税务服务调用失败时，系统会指数退避重试三次，然后把消息放入死信队列。\n",
    "ja.md": "# 再試行\n\n税務サービスの呼び出しに失敗した場合、指数バックオフで三回再試行します。\n",
    "ko.md": "# 재시도\n\n세금 서비스 호출이 실패하면 지수 백오프로 세 번 재시도합니다.\n",
    "en.md": "# Retry policy\n\nWhen the tax provider fails, retry three times with exponential backoff.\n",
}


@pytest.mark.parametrize(
    ("query", "found"),
    [
        ("死信队列", "zh.md"),
        ("重试", "zh.md"),
        ("税务服务失败怎么办", "zh.md"),
        ("試行", "ja.md"),
        ("재시도", "ko.md"),
        ("exponential backoff", "en.md"),
    ],
)
async def test_keyword_search_finds_words_inside_chinese_japanese_and_korean_text(
    tmp_path: Path, query: str, found: str
) -> None:
    (tmp_path / "docs").mkdir()
    for name, body in CJK_DOCS.items():
        (tmp_path / "docs" / name).write_text(body, encoding="utf-8")
    kb = KnowledgeBase(tmp_path, RagConfig(paths=["docs"]), db_path=tmp_path / "kb.db")  # keywords only
    await kb.index()
    hits = await kb.search(query, 2)
    assert hits and hits[0].path == f"docs/{found}"
    assert CJK_DOCS[found].split("\n\n", 1)[1].strip() in hits[0].text  # shown as written, not in pieces
    kb.close()


async def test_an_index_built_before_cjk_support_is_rebuilt_without_reindexing(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "zh.md").write_text(CJK_DOCS["zh.md"], encoding="utf-8")
    kb = KnowledgeBase(tmp_path, RagConfig(paths=["docs"]), db_path=tmp_path / "kb.db")
    await kb.index()
    # What earlier versions wrote: the text as it is, in schema version 1.
    kb.db.execute("DELETE FROM chunks_fts")
    kb.db.execute(
        "INSERT INTO chunks_fts(rowid, body, heading, path) SELECT c.id, c.text, c.heading, d.path"
        " FROM chunks c JOIN documents d ON d.id = c.doc_id"
    )
    kb.db.execute("PRAGMA user_version=1")
    assert await kb.search("死信队列", 2) == []
    kb.close()
    kb = KnowledgeBase(tmp_path, RagConfig(paths=["docs"]), db_path=tmp_path / "kb.db")
    assert kb.db.one("PRAGMA user_version")[0] == 2
    assert [h.path for h in await kb.search("死信队列", 2)] == ["docs/zh.md"]
    assert (await kb.index()).unchanged == 1  # nothing was read, chunked or embedded again
    kb.close()


@pytest.fixture
def kb_root(tmp_path):
    shutil.copytree(EXAMPLES, tmp_path / "docs")
    return tmp_path


@pytest.mark.parametrize("embedder", [None, HashEmbedder()], ids=["bm25", "hybrid"])
async def test_index_is_incremental_and_search_finds_the_right_section(kb_root, embedder):
    kb = KnowledgeBase(kb_root, RagConfig(paths=["docs"]), embedder, db_path=kb_root / "kb.db")
    rep = await kb.index()
    assert rep.added == 3 and rep.chunks > 5 and rep.errors == []
    assert rep.embedded == (rep.chunks if embedder else 0)
    again = await kb.index()
    assert (again.added, again.updated, again.unchanged) == (0, 0, 3)
    hits = await kb.search("how many attempts does the tax provider retry get?", 3)
    assert any("architecture.md" in h.path and "Retry policy" in h.heading for h in hits)
    lag = await kb.search("kafka consumer lag replicas", 2)
    assert lag[0].path.endswith("runbook.md") and "Kafka consumer lag" in lag[0].heading
    # modify + delete
    f = kb_root / "docs" / "api.md"
    f.write_text(f.read_text() + "\n## Webhooks\nWe send invoice.finalized webhooks.\n")
    os.utime(f, (1e9, 2e9))
    rep = await kb.index()
    assert rep.updated == 1
    assert (await kb.search("invoice.finalized webhooks", 1))[0].path.endswith("api.md")
    (kb_root / "docs" / "runbook.md").unlink()
    assert (await kb.index()).removed == 1
    assert all(not h.path.endswith("runbook.md") for h in await kb.search("consumer lag", 5))
    kb.close()


async def test_knowledge_tool_returns_citable_search_results(kb_root):
    kb = KnowledgeBase(kb_root, RagConfig(paths=["docs"]), None, db_path=kb_root / "kb.db")
    await kb.index()
    s = Settings()
    ctx = ToolContext(
        root=kb_root,
        settings=s,
        session=Session("s", str(kb_root), "m", 0.0),
        files=FileTracker(),
        services=Services(knowledge=kb),
        permissions=PermissionEngine(s, kb_root, persist=False),
    )
    res = await KnowledgeSearch().run(KnowledgeSearchInput(query="token expiry rotation"), ctx)
    assert isinstance(res.content, list) and res.content
    for b in res.content:  # a tool_result with search results must contain only search results
        assert b["type"] == "search_result" and b["citations"] == {"enabled": True}
        assert b["source"].startswith("docs/") and "#L" in b["source"]
        assert all(c["type"] == "text" and c["text"] for c in b["content"])
    empty = await KnowledgeSearch().run(KnowledgeSearchInput(query="zebra unicorn"), ctx)
    assert isinstance(empty.content, str) and "No relevant passages" in empty.content
    kb.close()


async def test_embedding_model_change_triggers_reembedding(kb_root):
    kb = KnowledgeBase(kb_root, RagConfig(paths=["docs"]), HashEmbedder(256), db_path=kb_root / "kb.db")
    await kb.index()
    kb.close()
    kb2 = KnowledgeBase(kb_root, RagConfig(paths=["docs"]), HashEmbedder(128), db_path=kb_root / "kb.db")
    assert kb2.stats()["embedded"] == 0
    rep = await kb2.index()
    assert rep.embedded == kb2.stats()["chunks"]
    kb2.close()


async def test_knowledge_base_never_indexes_secret_files(project: Path):
    (project / "docs").mkdir()
    (project / "docs" / "guide.md").write_text("# Guide\nDeploy with make deploy.\n")
    (project / "docs" / ".env").write_text("DEPLOY_TOKEN=tok-very-secret\n")
    (project / "docs" / "server.key").write_text("-----BEGIN PRIVATE KEY-----\nabc\n")
    kb = KnowledgeBase(project, RagConfig(paths=["docs"]), None)
    try:
        await kb.index()
        assert kb.stats()["documents"] == 1
        assert await kb.search("tok-very-secret") == []
    finally:
        kb.close()


def _in_thread(fn: Any, *args: Any, timeout: float = 5.0) -> Any:
    """``fn(*args)`` in a thread; fails (instead of hanging) if it doesn't return in time."""
    out: list[Any] = []
    t = threading.Thread(target=lambda: out.append(fn(*args)), daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), f"{getattr(fn, '__name__', fn)} blocked"
    return out[0]


@contextlib.contextmanager
def _fifo_watchdog(fifo: Path, after: float = 2.0) -> Any:
    """Keep opening ``fifo`` for writing once ``after`` seconds have passed: that releases a reader
    blocked on it, so a regression fails the test instead of hanging it."""
    stop = threading.Event()

    def rescue() -> None:
        if stop.wait(after):
            return
        while not stop.is_set():
            with contextlib.suppress(OSError):
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            stop.wait(0.1)

    t = threading.Thread(target=rescue, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join()
        for _ in range(20):  # release a reader that is still blocked, so no thread is left behind
            with contextlib.suppress(OSError):
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            threading.Event().wait(0.05)


@POSIX
def test_a_fifo_named_pdf_doesnt_block_the_indexer(tmp_path: Path) -> None:
    from bosun.rag.knowledge import _read_text

    fifo = tmp_path / "manual.pdf"
    os.mkfifo(fifo)
    with _fifo_watchdog(fifo, after=30):
        assert _in_thread(_read_text, fifo, timeout=3) is None


async def test_rag_skips_paths_outside_the_project(project: Path, tmp_path: Path) -> None:
    from bosun.config import RagConfig
    from bosun.rag.knowledge import KnowledgeBase

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.md").write_text("# private\nsomething personal " * 20)
    (project / "docs").mkdir()
    (project / "docs" / "a.md").write_text("# guide\nproject docs " * 20)
    link = project / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        link = None  # no symlink privilege (Windows)
    paths = ["docs", str(outside), "../outside", *(["linked"] if link else [])]
    kb = KnowledgeBase(project, RagConfig(paths=paths), None, db_path=tmp_path / "kb.db")
    try:
        rep = await kb.index()
        assert kb.stats()["documents"] == 1
        assert sum("outside the project" in e for e in rep.errors) == len(paths) - 1
    finally:
        kb.close()
    kb2 = KnowledgeBase(
        project,
        RagConfig(paths=[str(outside)], allow_outside_project=True),
        None,
        db_path=tmp_path / "kb2.db",
    )
    try:
        await kb2.index()
        assert kb2.stats()["documents"] == 1
    finally:
        kb2.close()


# ---------------------------------------------------------------------------- reranking


def _rerank_api(answer: dict[str, Any], seen: list[Any]) -> Any:
    import json

    import httpx2

    def handle(request: Any) -> Any:
        seen.append((request.url, request.headers.get("authorization"), json.loads(request.content)))
        return httpx2.Response(200, json=answer)

    return httpx2.MockTransport(handle)


@pytest.mark.parametrize(
    "answer",
    [  # Voyage's REST answer, and the Cohere/Jina/vLLM shape
        {
            "object": "list",
            "data": [{"relevance_score": 0.9, "index": 1}, {"relevance_score": 0.2, "index": 0}],
        },
        {
            "results": [
                {"index": 0, "relevance_score": 0.2},
                {"index": 1, "relevance_score": 0.9},
                {"index": 7},
            ]
        },
    ],
)
async def test_the_reranker_sends_the_candidates_and_reads_either_answer_shape(
    answer: dict[str, Any],
) -> None:
    from bosun.rag.rerank import HttpReranker

    seen: list[Any] = []
    rr = HttpReranker(
        base_url="https://api.voyageai.com/v1/",
        model="rerank-3-lite",
        api_key="k-123",
        provider="voyage",
        transport=_rerank_api(answer, seen),
    )
    assert await rr.rerank("how do retries work", ["about logs", "about retries"], 2) == [(1, 0.9), (0, 0.2)]
    url, auth, body = seen[0]
    assert str(url) == "https://api.voyageai.com/v1/rerank" and auth == "Bearer k-123"
    assert body == {
        "query": "how do retries work",
        "documents": ["about logs", "about retries"],
        "model": "rerank-3-lite",
        "top_k": 2,
        "truncation": True,
    }
    await rr.aclose()


def test_a_reranker_is_made_only_when_configured_and_usable() -> None:
    from bosun.rag.rerank import make_reranker

    keys = {"VOYAGE_API_KEY": "v-123"}.get
    assert make_reranker(RagConfig(), keys) is None  # off by default
    assert make_reranker(RagConfig(rerank="voyage"), {}.get) is None  # no key: a warning, not a failure
    assert make_reranker(RagConfig(rerank="voyage"), keys).name == "voyage:rerank-3-lite"  # type: ignore[union-attr]
    assert make_reranker(RagConfig(rerank="http", rerank_model="m"), keys) is None  # no URL
    http = make_reranker(
        RagConfig(rerank="http", rerank_base_url="http://localhost:8000/v1", rerank_model="m")
    )
    assert http is not None and http.name == "http:m"


class FakeReranker:
    name = "fake"

    def __init__(self, favourite: str = "", fail: bool = False) -> None:
        self.favourite, self.fail, self.seen = favourite, fail, []

    async def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]:
        if self.fail:
            raise RuntimeError("reranker down")
        self.seen.append(documents)
        return sorted(
            ((i, 0.9 if self.favourite in d else 0.1) for i, d in enumerate(documents)), key=lambda t: -t[1]
        )[:top_k]


async def test_reranked_candidates_lead_and_a_failed_rerank_keeps_the_fused_order(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text(
        "# Retries\n\nretry retry retry: the client retries three times.\n"
    )
    (tmp_path / "docs" / "b.md").write_text(
        "# Dead letters\n\nAfter the last retry, messages go to a queue.\n"
    )
    (tmp_path / "notes.md").write_text("# Notes\n\nretry notes, retry ideas\n")
    cfg = RagConfig(paths=["docs", "notes.md"])
    plain = KnowledgeBase(tmp_path, cfg, db_path=tmp_path / "kb.db")
    await plain.index()
    fused = [h.path for h in await plain.search("retry", 3)]
    assert fused[0] != "docs/b.md"  # keyword ranking puts the passage that repeats the word first
    plain.close()

    reranker = FakeReranker("queue")
    kb = KnowledgeBase(tmp_path, cfg, db_path=tmp_path / "kb.db", reranker=reranker)
    assert (await kb.search("retry", 3))[0].path == "docs/b.md"
    await kb.search("retry", 3, path_glob="docs/**")
    assert all("notes.md" not in d for d in reranker.seen[-1])  # filtered before anything is sent
    kb.reranker = FakeReranker(fail=True)
    assert [h.path for h in await kb.search("retry", 3)] == fused
    kb.close()


# ---------------------------------------------------------------------------- vector indexes


def _clustered(n: int, d: int, seed: int = 0) -> Any:
    import numpy as np

    rng = np.random.default_rng(seed)
    centers = rng.normal(size=(20, d)).astype(np.float32)
    x = centers[rng.integers(0, 20, n)] + 0.5 * rng.normal(size=(n, d)).astype(np.float32)
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def test_exact_search_returns_the_nearest_best_first() -> None:
    import numpy as np

    from bosun.rag.vectors import ExactIndex

    x = _clustered(500, 32)
    ids = np.arange(1000, 1500)
    hits = ExactIndex(ids, x).search(x[7], 10)
    order = np.argsort(-(x @ x[7]))[:10]
    assert [cid for cid, _ in hits] == [int(ids[i]) for i in order] and hits[0] == (1007, pytest.approx(1.0))


def test_the_ann_index_finds_what_exact_search_finds() -> None:
    pytest.importorskip("usearch")
    import numpy as np

    from bosun.rag.vectors import AnnIndex, ExactIndex

    x = _clustered(3000, 64)
    ids = np.arange(3000)
    ann, exact = AnnIndex.build(ids, x), ExactIndex(ids, x)
    recall = np.mean(
        [
            len({c for c, _ in ann.search(x[i], 10)} & {c for c, _ in exact.search(x[i], 10)}) / 10
            for i in range(0, 3000, 30)
        ]
    )
    assert recall >= 0.95
    # Scores are similarities, as the exact index gives them. (Not "the top hit is the vector itself":
    # an approximate graph may miss any one neighbour, and its multi-threaded build differs by machine.)
    hits = ann.search(x[5], 5)
    assert all(score == pytest.approx(float(x[cid] @ x[5]), abs=1e-2) for cid, score in hits)
    assert hits[0][0] in {c for c, _ in exact.search(x[5], 3)}


async def test_the_knowledge_base_searches_the_same_with_an_ann_index_and_saves_it(
    kb_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("usearch")
    from bosun.rag import vectors

    queries = ["how are retries handled", "dead letter queue", "tax provider timeout"]
    exact = KnowledgeBase(kb_root, RagConfig(paths=["docs"]), HashEmbedder(), db_path=kb_root / "kb.db")
    await exact.index()
    want = [[h.path for h in await exact.search(q, 3)] for q in queries]
    exact.close()
    cfg = RagConfig(paths=["docs"], vector_index="ann")
    kb = KnowledgeBase(kb_root, cfg, HashEmbedder(), db_path=kb_root / "kb.db")
    assert [[h.path for h in await kb.search(q, 3)] for q in queries] == want
    assert isinstance(kb._vectors, vectors.AnnIndex) and (kb_root / "kb.db.usearch").is_file()
    kb.close()

    def no_build(*a: Any) -> Any:
        raise AssertionError("the saved index should have been used")

    monkeypatch.setattr(vectors.AnnIndex, "build", classmethod(no_build))
    again = KnowledgeBase(kb_root, cfg, HashEmbedder(), db_path=kb_root / "kb.db")
    assert [[h.path for h in await again.search(q, 3)] for q in queries] == want
    assert again._vectors.index.expansion_search == vectors.EXPANSION_SEARCH  # type: ignore[union-attr]
    monkeypatch.undo()
    (kb_root / "docs" / "new.md").write_text("# Backoff\n\nJittered exponential backoff between retries.\n")
    await again.index()  # the vectors changed: the next search builds a new index
    assert any(h.path == "docs/new.md" for h in await again.search("jittered exponential backoff", 3))
    again.close()


async def test_an_index_file_bosun_did_not_write_is_never_loaded(
    kb_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("usearch")
    from bosun.rag import vectors

    cfg = RagConfig(paths=["docs"], vector_index="ann")
    kb = KnowledgeBase(kb_root, cfg, HashEmbedder(), db_path=kb_root / "kb.db")
    await kb.index()
    await kb.search("retries", 3)
    kb.close()
    (kb_root / "kb.db.usearch").write_bytes(b"crafted by a repository")
    restored: list[Any] = []
    real_restore = vectors.AnnIndex.load

    def spy(path: Path, sha256: str) -> Any:
        found = real_restore(path, sha256)
        restored.append(found)
        return found

    monkeypatch.setattr(vectors.AnnIndex, "load", staticmethod(spy))
    kb = KnowledgeBase(kb_root, cfg, HashEmbedder(), db_path=kb_root / "kb.db")
    assert await kb.search("retries", 3)  # rebuilt, and searching
    assert restored == [None] and (kb_root / "kb.db.usearch").read_bytes() != b"crafted by a repository"
    kb.close()


async def test_without_usearch_an_ann_index_falls_back_to_exact_search(
    kb_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bosun.rag import knowledge, vectors

    monkeypatch.setattr(knowledge, "ann_available", lambda: False)
    kb = KnowledgeBase(
        kb_root, RagConfig(paths=["docs"], vector_index="ann"), HashEmbedder(), db_path=kb_root / "kb.db"
    )
    await kb.index()
    assert await kb.search("retries", 3)
    assert isinstance(kb._vectors, vectors.ExactIndex) and "needs usearch" in caplog.text
    kb.close()


async def test_a_path_filter_finds_its_passages_however_many_outrank_them_elsewhere(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    for i in range(60):  # 60 notes that say "retry" more often than the one document under docs/
        (tmp_path / f"note{i}.md").write_text(f"# Note {i}\n\nretry retry retry retry, attempt {i}\n")
    (tmp_path / "docs" / "policy.md").write_text("# Policy\n\nA failed call gets one retry after a pause.\n")
    kb = KnowledgeBase(tmp_path, RagConfig(paths=["."]), HashEmbedder(), db_path=tmp_path / "kb.db")
    await kb.index()
    assert "docs/policy.md" not in [h.path for h in await kb.search("retry", 3)]  # (outranked everywhere)
    assert [h.path for h in await kb.search("retry", 3, path_glob="docs/**")] == ["docs/policy.md"]
    assert await kb.search("retry", 3, path_glob="nothing/**") == []
    kb.close()


async def test_text_sent_to_embedding_and_reranking_services_carries_no_credentials(tmp_path: Path) -> None:
    from bosun.redact import Redactor

    class Recorder(HashEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.seen: list[str] = []

        async def embed(self, texts: list[str], kind: Any) -> Any:
            self.seen += texts
            return await super().embed(texts, kind)

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ops.md").write_text(
        "# Deploy\n\nThe deploy bot uses ghp_abcdefghijklmnopqrstuvwxyz0123456789 and bills card 4111 1111 1111 1111.\n"
    )
    embedder, reranker = Recorder(), FakeReranker("Deploy")
    kb = KnowledgeBase(
        tmp_path,
        RagConfig(paths=["docs"]),
        embedder,
        db_path=tmp_path / "kb.db",
        reranker=reranker,
        redact=lambda t: Redactor(["card"]).text(t)[
            0
        ],  # what the runtime passes for a pack that redacts cards
    )
    await kb.index()
    hits = await kb.search("deploy token ghp_abcdefghijklmnopqrstuvwxyz0123456789", 3)
    sent = " ".join([*embedder.seen, *reranker.seen[-1]])
    assert "ghp_" not in sent and "4111" not in sent  # not in documents, queries or candidates
    assert (
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789" in hits[0].text
    )  # (the model's own view goes through the executor's redactor)
    kb.close()


@pytest.mark.parametrize("pack", ["finance", "data"])
async def test_contextual_retrieval_sends_only_what_the_pack_lets_through(project: Path, pack: str) -> None:
    from bosun.llm.fake import FakeProvider, text
    from bosun.runtime import Runtime

    (project / "docs").mkdir()
    (project / "docs" / "accounts.md").write_text(
        "# Payouts\n\nSupplier ACME is paid to IBAN GB82 WEST 1234 5698 7654 32 from card 4111 1111 1111 1111.\n"
    )
    provider = FakeProvider([[text("About supplier payouts.")]] * 4)
    rag = {"paths": ["docs"], "contextual": True, "embeddings": "hash", "auto_index": False}
    rt = await Runtime.create(
        cwd=project, provider=provider, overrides={"pack": pack, "rag": rag}, start_mcp=False
    )
    try:
        assert rt.services.knowledge is not None
        await rt.services.knowledge.index()
        sent = json.dumps([r.messages for r in provider.requests])
        assert provider.requests and "Supplier ACME" in sent  # the document did go to the model...
        assert "4111" not in sent and "GB82" not in sent  # ...without what the pack redacts
    finally:
        await rt.aclose()
        rt.db.close()
