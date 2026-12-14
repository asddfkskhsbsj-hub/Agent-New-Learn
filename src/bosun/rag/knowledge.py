"""Project knowledge base: incremental indexing + hybrid retrieval.

Storage is a per-project SQLite file (``.bosun/knowledge.db``): documents,
chunks with optional embeddings, and an FTS5 index (Chinese, Japanese and Korean
text indexed as two-character pieces, see ``bosun.storage.fts``). Retrieval fuses BM25 and
vector rankings with Reciprocal Rank Fusion (robust to their different score
scales), optionally re-scores the best candidates with a reranker (``bosun.rag.rerank``),
then merges adjacent chunks into passages ("small-to-big").

Vector search is exact by default; ``rag.vector_index = "ann"`` uses an HNSW
graph instead (``bosun.rag.vectors``, which measures both).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from bosun import textio
from bosun.config import RagConfig
from bosun.paths import UnsafePath, project_state_dir
from bosun.rag.chunking import TEXT_EXT, Chunk, chunk_document
from bosun.rag.embeddings import Embedder
from bosun.rag.rerank import Reranker
from bosun.rag.vectors import AnnIndex, ExactIndex, VectorIndex, ann_available
from bosun.redact import Redactor
from bosun.storage.db import Database
from bosun.storage.fts import index_text, match_query
from bosun.tools.walk import glob_match, looks_secret, walk_files

log = logging.getLogger(__name__)

KB_MIGRATIONS = [
    """
    CREATE TABLE documents (
        id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, sha TEXT NOT NULL, mtime REAL NOT NULL,
        size INTEGER NOT NULL, indexed_at REAL NOT NULL, chunks INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE chunks (
        id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        ord INTEGER NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
        heading TEXT NOT NULL DEFAULT '', text TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', embedding BLOB
    );
    CREATE INDEX chunks_doc ON chunks(doc_id, ord);
    CREATE VIRTUAL TABLE chunks_fts USING fts5(body, heading, path, tokenize='porter unicode61');
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    """,
    # v2: the index holds text prepared by rein_fts (Chinese, Japanese and Korean as two-character pieces).
    """
    DELETE FROM chunks_fts;
    INSERT INTO chunks_fts(rowid, body, heading, path)
        SELECT c.id, rein_fts(CASE WHEN c.context != '' THEN c.context || char(10) || c.text ELSE c.text END),
               rein_fts(c.heading), d.path
        FROM chunks c JOIN documents d ON d.id = c.doc_id;
    """,
]

Contextualizer = Callable[[str, str], Awaitable[str]]
# Text sent to an embedding or reranking service never carries credentials, whatever the pack.
_CREDENTIALS = Redactor(["secrets", "assignments"])


@dataclass(slots=True)
class Hit:
    path: str
    start_line: int
    end_line: int
    heading: str
    text: str
    score: float
    chunk_ids: list[int] = field(default_factory=list)

    @property
    def source(self) -> str:
        return f"{self.path}#L{self.start_line}-L{self.end_line}"


@dataclass(slots=True)
class IndexReport:
    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    chunks: int = 0
    embedded: int = 0
    errors: list[str] = field(default_factory=list)
    seconds: float = 0.0


class KnowledgeBase:
    def __init__(
        self,
        root: Path,
        cfg: RagConfig,
        embedder: Embedder | None = None,
        *,
        db_path: Path | None = None,
        contextualizer: Contextualizer | None = None,
        reranker: Reranker | None = None,
        redact: Callable[[str], str] | None = None,
    ) -> None:
        self.root = root.resolve()
        self.cfg = cfg
        self.embedder = embedder
        self.contextualizer = contextualizer
        self.reranker = reranker
        self.redact = redact  # the pack's redaction, for what leaves the machine (see _egress)
        self._outside: list[str] = []  # configured paths the last collection skipped (outside the project)
        if db_path is None:  # the project's own: in a real .bosun folder, and not a link (SQLite follows one)
            project_state_dir(root)
            if (root / ".bosun" / "knowledge.db").is_symlink():
                raise UnsafePath(
                    f"{root / '.bosun' / 'knowledge.db'} is a link: bosun won't write through it"
                )
        path = db_path or (root / ".bosun" / "knowledge.db")
        self.db = Database(path, migrations=KB_MIGRATIONS)
        self._ann_path = path.with_name(path.name + ".usearch")  # (git-ignored with knowledge.db*)
        self._vectors: VectorIndex | None = None  # loaded at the first vector search after a change
        self._vector_count = 0
        self._lock = asyncio.Lock()
        model = self._meta("embedding_model")
        if embedder is not None and model not in (None, embedder.name):
            log.info("embedding model changed (%s -> %s); vectors will be rebuilt", model, embedder.name)
            self.db.execute("UPDATE chunks SET embedding = NULL")
        if embedder is not None:
            self._set_meta("embedding_model", embedder.name)

    def _egress(self, text: str) -> str:
        """``text`` as it may be sent to an embedding or reranking service: credentials removed, and what
        the pack redacts. (Local embedders get the same text, so vectors don't depend on where they come
        from.)"""
        text = _CREDENTIALS.text(text)[0]
        return self.redact(text) if self.redact is not None else text

    # ---------------------------------------------------------------- metadata

    def _meta(self, key: str) -> str | None:
        row = self.db.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def stats(self) -> dict[str, object]:
        docs = self.db.query("SELECT COUNT(*) AS n FROM documents")[0]["n"]
        row = self.db.query("SELECT COUNT(*) AS n, COUNT(embedding) AS e FROM chunks")[0]
        return {
            "documents": docs,
            "chunks": row["n"],
            "embedded": row["e"],
            "embeddings": self.embedder.name if self.embedder else "none (keyword search only)",
        }

    def is_empty(self) -> bool:
        return self.db.one("SELECT 1 AS x FROM documents LIMIT 1") is None

    # ---------------------------------------------------------------- indexing

    def _collect(self, paths: list[str]) -> list[Path]:
        files: list[Path] = []
        root = self.root.resolve()
        self._outside = []
        for p in paths:
            target = (self.root / p).resolve() if not Path(p).is_absolute() else Path(p).resolve()
            if not self.cfg.allow_outside_project and not target.is_relative_to(root):
                log.warning("not indexing %s: it resolves outside the project (%s)", p, target)
                self._outside.append(p)
                continue
            if target.is_file():
                files.append(target)
            elif target.is_dir():
                files += list(walk_files(target, extra_excludes=self.cfg.exclude or None))
        limit = self.cfg.max_file_kb * 1024
        out = []
        for f in dict.fromkeys(files):
            name = f.name.lower()
            if looks_secret(f):  # .env, keys, credentials: never into an index the model can query
                log.info("not indexing %s (looks like it holds secrets)", f)
                continue
            if f.is_symlink():  # a link out of the project would index a file outside it
                target = f.resolve()
                if not target.is_relative_to(self.root) or looks_secret(target):
                    log.info("not indexing %s (links outside the project)", f)
                    continue
            try:
                size = f.stat().st_size
            except OSError:  # vanished or unreadable since the walk
                continue
            if (
                f.suffix.lower() in TEXT_EXT or name in ("readme", "license", "makefile", "dockerfile")
            ) and size <= limit:
                out.append(f)
        return out

    def _rel(self, p: Path) -> str:
        try:
            return p.relative_to(self.root).as_posix()
        except ValueError:
            return str(p)

    async def index(
        self,
        paths: list[str] | None = None,
        *,
        force: bool = False,
        progress: Callable[[str, int, int], None] | None = None,
    ) -> IndexReport:
        async with self._lock:
            t0 = time.monotonic()
            rep = IndexReport()
            scope = paths or self.cfg.paths
            if not scope:
                return rep
            files = await asyncio.to_thread(self._collect, scope)
            rep.errors += [
                f"{p}: outside the project, not indexed (set rag.allow_outside_project = true to index it)"
                for p in self._outside
            ]
            existing = {
                r["path"]: r for r in self.db.query("SELECT id, path, sha, mtime, size FROM documents")
            }
            seen: set[str] = set()
            for n, f in enumerate(files, 1):
                rel = self._rel(f)
                seen.add(rel)
                if progress:
                    progress(rel, n, len(files))
                try:
                    changed = await self._index_file(f, rel, existing.get(rel), force, rep)
                except Exception as e:  # one bad file must not abort the run
                    log.exception("indexing %s failed", rel)
                    rep.errors.append(f"{rel}: {type(e).__name__}: {e}")
                    continue
                if changed is None:
                    rep.unchanged += 1
            # Remove documents that disappeared from the indexed scope.
            scoped = [self._rel((self.root / p).resolve()) for p in scope]
            for rel, row in existing.items():
                in_scope = any(
                    rel == s or rel.startswith(s.rstrip("/") + "/") or s in (".", "") for s in scoped
                )
                if in_scope and rel not in seen:
                    with self.db.tx() as c:
                        self._delete_doc(row["id"], c)
                    rep.removed += 1
            rep.embedded += await self._embed_missing()
            self._vectors = None
            rep.seconds = time.monotonic() - t0
            return rep

    async def _index_file(
        self, f: Path, rel: str, row: sqlite3.Row | None, force: bool, rep: IndexReport
    ) -> bool | None:
        st = f.stat()
        if row is not None and not force and row["mtime"] == st.st_mtime and row["size"] == st.st_size:  # type: ignore[index]
            return None
        text = await asyncio.to_thread(_read_text, f)
        if text is None:
            return None
        sha = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
        if row is not None and not force and row["sha"] == sha:  # type: ignore[index]
            self.db.execute(
                "UPDATE documents SET mtime=?, size=? WHERE id=?", (st.st_mtime, st.st_size, row["id"])
            )  # type: ignore[index]
            return None
        chunks = chunk_document(f, text, self.cfg.chunk_tokens, self.cfg.chunk_overlap_tokens)
        contexts = [""] * len(chunks)
        if self.contextualizer is not None and chunks:
            contexts = await self._contextualize(text, chunks)
        with self.db.tx() as c:
            if row is not None:
                self._delete_doc(row["id"], c)  # type: ignore[index]
            cur = c.execute(
                "INSERT INTO documents(path, sha, mtime, size, indexed_at, chunks) VALUES (?,?,?,?,?,?)",
                (rel, sha, st.st_mtime, st.st_size, time.time(), len(chunks)),
            )
            doc_id = cur.lastrowid
            for i, (ch, ctx) in enumerate(zip(chunks, contexts, strict=True)):
                cid = c.execute(
                    "INSERT INTO chunks(doc_id, ord, start_line, end_line, heading, text, context) VALUES (?,?,?,?,?,?,?)",
                    (doc_id, i, ch.start_line, ch.end_line, ch.heading, ch.text, ctx),
                ).lastrowid
                c.execute(
                    "INSERT INTO chunks_fts(rowid, body, heading, path) VALUES (?,?,?,?)",
                    (cid, index_text(f"{ctx}\n{ch.text}" if ctx else ch.text), index_text(ch.heading), rel),
                )
        rep.chunks += len(chunks)
        if row is None:
            rep.added += 1
        else:
            rep.updated += 1
        return True

    def _delete_doc(self, doc_id: int, c: object | None = None) -> None:
        conn = c or self.db.conn
        ids = [r[0] for r in conn.execute("SELECT id FROM chunks WHERE doc_id=?", (doc_id,)).fetchall()]  # type: ignore[attr-defined]
        for cid in ids:
            conn.execute("DELETE FROM chunks_fts WHERE rowid=?", (cid,))  # type: ignore[attr-defined]
        conn.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))  # type: ignore[attr-defined]
        conn.execute("DELETE FROM documents WHERE id=?", (doc_id,))  # type: ignore[attr-defined]

    async def _contextualize(self, doc: str, chunks: list[Chunk]) -> list[str]:
        """A model's line of context per chunk. The document and the chunk leave the machine, so they go
        through the pack's redaction first, as embeddings and reranking do (_egress)."""
        assert self.contextualizer is not None
        sem = asyncio.Semaphore(4)
        doc = self._egress(doc)

        async def one(ch: Chunk) -> str:
            async with sem:
                try:
                    return (await self.contextualizer(doc, self._egress(ch.text))).strip()[:600]  # type: ignore[misc]
                except Exception as e:
                    log.warning("contextual retrieval failed for a chunk: %s", e)
                    return ""

        return list(await asyncio.gather(*(one(c) for c in chunks)))

    async def _embed_missing(self) -> int:
        if self.embedder is None:
            return 0
        rows = self.db.query(
            "SELECT c.id, c.text, c.context, c.heading, d.path FROM chunks c JOIN documents d ON d.id=c.doc_id"
            " WHERE c.embedding IS NULL"
        )
        done = 0
        for i in range(0, len(rows), 128):
            batch = rows[i : i + 128]
            texts = [
                self._egress(f"{r['path']} > {r['heading']}\n{r['context']}\n{r['text']}".strip())
                for r in batch
            ]
            try:
                vecs = await self.embedder.embed(texts, "document")
            except Exception as e:
                log.warning("embedding failed (%s); keyword search still works", e)
                break
            with self.db.tx() as c:
                for r, v in zip(batch, vecs, strict=True):
                    c.execute(
                        "UPDATE chunks SET embedding=? WHERE id=?",
                        (np.asarray(v, np.float32).tobytes(), r["id"]),
                    )
            done += len(batch)
        return done

    # ---------------------------------------------------------------- search

    def _scope(self, path_glob: str | None) -> list[int] | None:
        """The ids of the documents ``path_glob`` keeps; None when there is no filter."""
        if not path_glob:
            return None
        return [
            r["id"]
            for r in self.db.query("SELECT id, path FROM documents")
            if glob_match(path_glob, r["path"], basename_anywhere=True)
        ]

    def _bm25(self, query: str, n: int, docs: list[int] | None = None) -> list[int]:
        q = match_query(query)
        if not q:
            return []
        if docs is None:
            rows = self.db.query(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?"
                " ORDER BY bm25(chunks_fts, 1.0, 2.0, 1.5) LIMIT ?",
                (q, n),
            )
        else:  # the filter applies before the limit, so a narrow path still gets its best n
            rows = self.db.query(
                "SELECT chunks_fts.rowid FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid"
                " WHERE chunks_fts MATCH ? AND c.doc_id IN (SELECT value FROM json_each(?))"
                " ORDER BY bm25(chunks_fts, 1.0, 2.0, 1.5) LIMIT ?",
                (q, json.dumps(docs), n),
            )
        return [r["rowid"] for r in rows]

    def _scoped_vectors(self, docs: list[int]) -> ExactIndex:
        """Exact search over the vectors of ``docs`` only (an index of everything would fill its top n with
        chunks the filter then drops)."""
        rows = self.db.query(
            "SELECT id, embedding FROM chunks WHERE embedding IS NOT NULL"
            " AND doc_id IN (SELECT value FROM json_each(?))",
            (json.dumps(docs),),
        )
        if not rows:
            return ExactIndex(np.zeros(0, np.int64), np.zeros((0, 1), np.float32))
        ids = np.array([r["id"] for r in rows], dtype=np.int64)
        return ExactIndex(ids, np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]))

    def _load_vectors(self) -> VectorIndex:
        assert self.embedder is not None
        stats = self.db.one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(id), 0) AS s, COALESCE(MAX(id), 0) AS m"
            " FROM chunks WHERE embedding IS NOT NULL"
        )
        self._vector_count = int(stats["n"]) if stats else 0
        ann = self.cfg.vector_index == "ann"
        if ann and not ann_available():
            log.warning(
                "rag.vector_index = 'ann' needs usearch (pip install 'bosun-agent[ann]'); searching exactly"
            )
            ann = False
        # Changes whenever a chunk is added, removed or re-embedded (re-indexing gives chunks new ids).
        signature = f"{self.embedder.name}:{stats['n']}:{stats['s']}:{stats['m']}" if stats else ""
        if ann and self._vector_count and self._meta("ann_signature") == signature:
            if (loaded := AnnIndex.load(self._ann_path, self._meta("ann_sha256") or "")) is not None:
                return loaded
        rows = self.db.query("SELECT id, embedding FROM chunks WHERE embedding IS NOT NULL")
        if not rows:
            return ExactIndex(np.zeros(0, np.int64), np.zeros((0, 1), np.float32))
        ids = np.array([r["id"] for r in rows], dtype=np.int64)
        matrix = np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows])
        if not ann:
            return ExactIndex(ids, matrix)
        t0 = time.monotonic()
        built = AnnIndex.build(ids, matrix)
        log.info("built the vector index (%d chunks) in %.1f s", len(ids), time.monotonic() - t0)
        try:
            self._set_meta("ann_sha256", built.save(self._ann_path))
            self._set_meta("ann_signature", signature)
        except OSError as e:  # it still works for this process
            log.warning("cannot save the vector index to %s: %s", self._ann_path, e)
        return built

    async def _vector_search(self, query: str, n: int, docs: list[int] | None = None) -> list[int]:
        if self.embedder is None:
            return []
        index: VectorIndex
        if docs is None:
            if self._vectors is None:
                self._vectors = await asyncio.to_thread(self._load_vectors)
            index, count = self._vectors, self._vector_count
        else:
            scoped = await asyncio.to_thread(self._scoped_vectors, docs)
            index, count = scoped, len(scoped.ids)
        if count == 0:
            return []  # (no query embedding to pay for)
        try:
            q = (await self.embedder.embed([self._egress(query)], "query"))[0]
        except Exception as e:
            log.warning("query embedding failed: %s", e)
            return []
        return [cid for cid, score in index.search(q, n) if score > 0.1]

    async def search(self, query: str, k: int | None = None, path_glob: str | None = None) -> list[Hit]:
        k = k or self.cfg.top_k
        pool = max(40, k * 8)
        docs = await asyncio.to_thread(self._scope, path_glob)
        if docs == []:
            return []
        lexical = await asyncio.to_thread(self._bm25, query, pool, docs)
        semantic = await self._vector_search(query, pool, docs)
        fused: dict[int, float] = {}
        for ranking in (lexical, semantic):
            for rank, cid in enumerate(ranking):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (60 + rank + 1)
        if not fused:
            return []
        ids = sorted(fused, key=fused.get, reverse=True)[:pool]  # type: ignore[arg-type]
        marks = ",".join("?" * len(ids))
        rows = {
            r["id"]: r
            for r in self.db.query(
                f"SELECT c.id, c.doc_id, c.ord, c.start_line, c.end_line, c.heading, c.text, d.path FROM chunks c"
                f" JOIN documents d ON d.id=c.doc_id WHERE c.id IN ({marks})",
                ids,
            )
        }
        ids = [cid for cid in ids if cid in rows]
        scores = dict(fused)
        if self.reranker is not None and ids:
            ids = await self._rerank(query, ids, rows, scores)
        hits: list[Hit] = []
        taken: dict[tuple[int, int], Hit] = {}
        for cid in ids:
            r = rows[cid]
            # Merge with an already selected neighbour from the same document.
            prev, nxt = taken.get((r["doc_id"], r["ord"] - 1)), taken.get((r["doc_id"], r["ord"] + 1))
            neighbour = prev or nxt
            if neighbour is not None and len(neighbour.text) < 6000:
                if prev is neighbour:
                    neighbour.text = f"{neighbour.text}\n{r['text']}"
                    neighbour.end_line = max(neighbour.end_line, r["end_line"])
                else:
                    neighbour.text = f"{r['text']}\n{neighbour.text}"
                    neighbour.start_line = min(neighbour.start_line, r["start_line"])
                neighbour.chunk_ids.append(cid)
                neighbour.score = max(neighbour.score, scores[cid])  # best chunk, not a sum (no length bias)
                taken[(r["doc_id"], r["ord"])] = neighbour
                continue
            if len(hits) >= k:
                continue
            h = Hit(r["path"], r["start_line"], r["end_line"], r["heading"], r["text"], scores[cid], [cid])
            hits.append(h)
            taken[(r["doc_id"], r["ord"])] = h
        return sorted(hits, key=lambda h: h.score, reverse=True)

    async def _rerank(
        self, query: str, ids: list[int], rows: dict[int, sqlite3.Row], scores: dict[int, float]
    ) -> list[int]:
        """``ids`` with the best candidates in the reranker's order, their scores above every fused one
        (a fused score is below 0.04, a reranked one 1 + relevance). Unchanged if the reranker fails."""
        assert self.reranker is not None
        cands = ids[: self.cfg.rerank_candidates]
        docs = [self._egress(f"{rows[c]['path']} > {rows[c]['heading']}\n{rows[c]['text']}") for c in cands]
        try:
            ranked = await self.reranker.rerank(self._egress(query), docs, len(cands))
        except Exception as e:
            log.warning("reranking failed (%s); using the fused order", e)
            return ids
        order = [cands[i] for i, _ in ranked]
        for (_, relevance), cid in zip(ranked, order, strict=True):
            scores[cid] = 1.0 + relevance
        return [*order, *(c for c in ids if c not in set(order))]

    def close(self) -> None:
        self.db.close()


def _read_text(f: Path) -> str | None:
    if not f.is_file():
        return None  # a FIFO would block the indexer until something writes to it
    if f.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            log.info("skipping %s (pip install 'bosun-agent[pdf]' to index PDFs)", f)
            return None
        reader = PdfReader(str(f))
        return "\n\n".join((p.extract_text() or "") for p in reader.pages)
    with textio.open_regular(f) as fh:
        if textio.looks_binary(fh.read(8192)):
            return None
    return textio.printable(textio.read_text(f).text)  # its own encoding (UTF-8, cp932, ...)
