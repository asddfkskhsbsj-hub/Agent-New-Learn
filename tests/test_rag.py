"""The knowledge base: chunking, indexing, search, and what it never indexes."""

from __future__ import annotations

import contextlib
import os
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest

from rein.config import RagConfig, Settings
from rein.core.permissions import PermissionEngine
from rein.core.session import Session
from rein.rag.chunking import chunk_document
from rein.rag.embeddings import HashEmbedder
from rein.rag.knowledge import KnowledgeBase
from rein.tools.base import FileTracker, Services, ToolContext
from rein.tools.knowledge import KnowledgeSearch, KnowledgeSearchInput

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
    from rein.rag.knowledge import _read_text

    fifo = tmp_path / "manual.pdf"
    os.mkfifo(fifo)
    with _fifo_watchdog(fifo, after=30):
        assert _in_thread(_read_text, fifo, timeout=3) is None


async def test_rag_skips_paths_outside_the_project(project: Path, tmp_path: Path) -> None:
    from rein.config import RagConfig
    from rein.rag.knowledge import KnowledgeBase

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
