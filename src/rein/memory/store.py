"""Long-term memory.

Short-term memory is the conversation window itself (see core.context). This
module is the long-term store that survives across sessions:

* **Semantic memories** (preferences, facts, procedures) scoped to the user
  (all projects) or to one project, plus **episodes** (summaries of past work,
  written when a conversation is compacted).
* **Retrieval** fuses FTS5/BM25 and vector similarity (when an embedder is
  configured), then blends in importance and recency, in the spirit of the
  Generative Agents relevance/importance/recency score.
* **Write paths**: the model's ``memory_save`` tool, the user's ``#`` shortcut,
  and a background **extractor** that reviews recent turns with a small model
  using structured outputs and emits add/update/delete operations against the
  related memories it was shown (so near-duplicates get merged, not piled up).
* **Secrets** never get in, whoever proposes the memory: every write is checked by
  :class:`~rein.memory.guard.SecretGuard`, the extractor sees the conversation with
  secrets masked, and what is read back is masked too (also secrets stored by
  earlier versions, which opening the store masks in place).
"""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from rein.core.messages import Message, blocks, user_message
from rein.core.prompts import MEMORY_EXTRACTION_PROMPT
from rein.llm.base import ModelRequest, Provider, complete
from rein.memory.guard import SecretGuard
from rein.rag.embeddings import Embedder
from rein.storage.db import Database
from rein.storage.fts import match_query, terms

log = logging.getLogger(__name__)

KINDS = ("preference", "fact", "procedure", "episode")

EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "operations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["add", "update", "delete"]},
                    "id": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                    "content": {"type": "string"},
                    "kind": {"type": "string", "enum": ["preference", "fact", "procedure"]},
                    "scope": {"type": "string", "enum": ["user", "project"]},
                    "importance": {"type": "integer"},
                },
                "required": ["op", "id", "content", "kind", "scope", "importance"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["operations"],
    "additionalProperties": False,
}


class ExtractionError(RuntimeError):
    """The extractor's answer could not be used (the turns it covered are retried)."""


EXTRACTION_FIELDS = frozenset(EXTRACTION_SCHEMA["properties"]["operations"]["items"]["required"])


@dataclass(slots=True)
class Memory:
    id: int
    scope: str
    kind: str
    content: str
    importance: int
    pinned: bool
    created_at: float
    updated_at: float
    use_count: int

    def render(self) -> str:
        return f"[#{self.id} {self.scope}/{self.kind}] {self.content}"


class MemoryStore:
    def __init__(
        self,
        db: Database,
        project: str,
        embedder: Embedder | None = None,
        *,
        guard: SecretGuard | None = None,
        redact: Callable[[str], str] | None = None,
        user_scope: bool = True,
    ) -> None:
        """``redact``: the pack's redactor, applied to everything stored (memories, episodes, what the extractor
        reads) and to everything read back, so a memory never carries what the pack keeps from the model.
        ``user_scope=False``: memories stay in this project (a pack whose data stays on this machine: a
        user-wide memory would reach other projects' prompts and models)."""
        self.db = db
        self.project = project
        self.embedder = embedder
        self.guard = guard or SecretGuard()
        self._redact = redact
        self.user_scope = user_scope
        self._stale = True  # memories may lack a vector of this model (until a refresh finds none)
        self._embedding = asyncio.Lock()
        self._mask_stored()

    def _clean(self, text: str) -> str:
        """What may be stored or read back: the pack's redaction applied (secrets are the guard's)."""
        return self._redact(text) if self._redact is not None else text

    def _mask_stored(self) -> None:
        """Mask, in place, secrets that memories already hold (stored by earlier versions, or a key
        rotated into the environment since): they must not stay at rest, in the index or in a vector. With a
        pack's redaction, this store's own rows are redacted in place too (written before the pack was)."""
        masked = 0
        for r in self.db.query("SELECT id, content FROM memories"):
            clean = self.guard.mask(r["content"])
            if clean != r["content"]:
                self.db.execute("UPDATE memories SET content=?, embedding=NULL WHERE id=?", (clean, r["id"]))
                masked += 1
        if masked:
            log.warning("masked secrets in %d stored memor%s", masked, "y" if masked == 1 else "ies")
        if self._redact is None:
            return
        redacted = 0
        rows = self.db.query(
            f"SELECT id, content FROM memories WHERE {self._visible_sql()}", self._visible_params()
        )
        for r in rows:
            clean = self._clean(r["content"])
            if clean != r["content"]:
                self.db.execute("UPDATE memories SET content=?, embedding=NULL WHERE id=?", (clean, r["id"]))
                redacted += 1
        if redacted:
            log.info(
                "redacted %d stored memor%s for this project's pack",
                redacted,
                "y" if redacted == 1 else "ies",
            )

    def _row(self, r: Any) -> Memory:
        return Memory(
            r["id"],
            r["scope"],
            r["kind"],
            self._clean(self.guard.mask(r["content"])),
            r["importance"],
            bool(r["pinned"]),
            r["created_at"],
            r["updated_at"],
            r["use_count"],
        )

    # ---------------------------------------------------------------- writes

    async def add(
        self,
        content: str,
        *,
        kind: str = "fact",
        scope: str = "project",
        importance: int = 3,
        pinned: bool = False,
        source_session: str | None = None,
        dedupe: bool = True,
    ) -> tuple[int, bool]:
        """Insert a memory; returns (id, created). A near-duplicate updates the existing row instead."""
        content = self._clean(" ".join(content.split()))
        if not content:
            raise ValueError("empty memory")
        self.guard.check(content)
        kind = kind if kind in KINDS else "fact"
        scope = "user" if scope == "user" and self.user_scope else "project"
        importance = max(1, min(5, int(importance)))
        emb = await self._embed(content)
        if dedupe:
            dup = await self._near_duplicate(content, emb, scope)
            if dup is not None:
                self.update(
                    dup.id, content=content, importance=max(importance, dup.importance), embedding=emb
                )
                return dup.id, False
        if emb is None:
            self._stale = True
        now = time.time()
        cur = self.db.execute(
            "INSERT INTO memories(scope, project, kind, content, importance, pinned, source_session, created_at,"
            " updated_at, embedding, embedding_model) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                scope,
                None if scope == "user" else self.project,
                kind,
                content,
                importance,
                int(pinned),
                source_session,
                now,
                now,
                emb.tobytes() if emb is not None else None,
                self.embedder.name if self.embedder else None,
            ),
        )
        return int(cur.lastrowid or 0), True

    def update(
        self,
        memory_id: int,
        *,
        content: str | None = None,
        importance: int | None = None,
        pinned: bool | None = None,
        embedding: np.ndarray | None = None,
    ) -> bool:
        sets: builtins.list[str] = ["updated_at=?"]
        params: builtins.list[Any] = [time.time()]
        if content is not None:
            content = self._clean(" ".join(content.split()))
            if not content:
                raise ValueError("empty memory")
            self.guard.check(content)  # (every write path, not just add)
            sets.append("content=?")
            params.append(content)
        if importance is not None:
            sets.append("importance=?")
            params.append(max(1, min(5, int(importance))))
        if pinned is not None:
            sets.append("pinned=?")
            params.append(int(pinned))
        if embedding is not None:
            sets += ["embedding=?", "embedding_model=?"]
            params += [embedding.tobytes(), self.embedder.name if self.embedder else None]
        elif content is not None:  # a vector of the old content would find the memory for the wrong things
            sets += ["embedding=NULL", "embedding_model=NULL"]
            self._stale = True
        params.append(memory_id)
        cur = self.db.execute(
            f"UPDATE memories SET {', '.join(sets)} WHERE id=? AND {self._visible_sql()}",
            (*params, *self._visible_params()),
        )
        return cur.rowcount > 0

    def delete(self, memory_id: int) -> bool:
        cur = self.db.execute(
            f"DELETE FROM memories WHERE id=? AND {self._visible_sql()}", (memory_id, *self._visible_params())
        )
        return cur.rowcount > 0

    async def add_episode(self, summary: str, session_id: str) -> None:
        text = self._clean(self.guard.mask(" ".join(summary.split())))[:1500]  # kept, its secrets not
        if text:
            await self.add(
                f"Earlier session ({time.strftime('%Y-%m-%d')}): {text}",
                kind="episode",
                scope="project",
                importance=2,
                source_session=session_id,
                dedupe=False,
            )

    # ---------------------------------------------------------------- reads

    def _visible_sql(self, alias: str = "") -> str:
        """The rows this store may read: its project's, and user-wide ones unless its pack keeps data in the
        project (then it reads none from elsewhere either: fail closed). Quarantined rows: never."""
        a = f"{alias}." if alias else ""
        own = f"({a}scope='project' AND {a}project=?)"
        return f"({a}scope='user' OR {own})" if self.user_scope else own

    def _visible_params(self) -> tuple[Any, ...]:
        return (self.project,)

    def list(
        self, scope: str | None = None, kind: str | None = None, limit: int = 200
    ) -> builtins.list[Memory]:
        q = f"SELECT * FROM memories WHERE {self._visible_sql()}"
        params: list[Any] = list(self._visible_params())
        if scope:
            q += " AND scope=?"
            params.append(scope)
        if kind:
            q += " AND kind=?"
            params.append(kind)
        q += " ORDER BY pinned DESC, importance DESC, updated_at DESC LIMIT ?"
        params.append(limit)
        return [self._row(r) for r in self.db.query(q, params)]

    def core(self, limit: int = 12) -> builtins.list[str]:
        """Pinned and high-importance non-episodic memories for the system prompt."""
        rows = self.db.query(
            f"SELECT * FROM memories WHERE {self._visible_sql()} AND kind != 'episode' AND (pinned=1 OR importance>=4)"
            " ORDER BY pinned DESC, importance DESC, updated_at DESC LIMIT ?",
            (*self._visible_params(), limit),
        )
        return [f"[{r['scope']}/{r['kind']}] {self._clean(self.guard.mask(r['content']))}" for r in rows]

    async def search(
        self, query: str, k: int = 5, *, kinds: tuple[str, ...] | None = None, exclude: set[int] | None = None
    ) -> builtins.list[tuple[Memory, float]]:
        exclude = exclude or set()
        cands: dict[int, float] = {}
        if (q := match_query(query)) is not None:
            rows = self.db.query(
                f"SELECT m.id FROM memories_fts f JOIN memories m ON m.id = f.rowid WHERE memories_fts MATCH ?"
                f" AND {self._visible_sql('m')} ORDER BY bm25(memories_fts) LIMIT 30",
                (q, *self._visible_params()),
            )
            for rank, r in enumerate(rows):
                cands[r["id"]] = cands.get(r["id"], 0.0) + 1.0 / (60 + rank + 1)
        qv = await self._embed(query, kind="query")
        if qv is not None:
            await self._embed_stale()
            rows = [  # only this model's vectors: another model's live in a different space
                r
                for r in self.db.query(
                    f"SELECT id, embedding FROM memories WHERE embedding IS NOT NULL AND embedding_model=?"
                    f" AND {self._visible_sql()}",
                    (self.embedder.name if self.embedder else None, *self._visible_params()),
                )
                if len(r["embedding"]) == qv.nbytes
            ]
            if rows:
                mat = np.stack([np.frombuffer(r["embedding"], np.float32) for r in rows])
                sims = mat @ qv
                order = np.argsort(-sims)[:30]
                for rank, i in enumerate(order):
                    if sims[i] >= 0.35:
                        mid = rows[int(i)]["id"]
                        cands[mid] = cands.get(mid, 0.0) + 1.0 / (60 + rank + 1)
        if not cands:
            return []
        ids = [i for i in cands if i not in exclude]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        mems = {
            r["id"]: self._row(r) for r in self.db.query(f"SELECT * FROM memories WHERE id IN ({marks})", ids)
        }
        top = max(cands.values())
        now = time.time()
        scored = []
        for mid in ids:
            m = mems.get(mid)
            if m is None or (kinds and m.kind not in kinds):
                continue
            recency = math.exp(-(now - m.updated_at) / (86400 * 45))
            score = cands[mid] / top + 0.15 * (m.importance / 5) + 0.1 * recency + (0.1 if m.pinned else 0)
            scored.append((m, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:k]

    async def recall(self, text: str, *, k: int, already: set[int]) -> builtins.list[Memory]:
        hits = [m for m, s in await self.search(text, k, exclude=already) if s >= 0.5]
        if hits:
            now = time.time()
            with self.db.tx() as c:
                for m in hits:
                    c.execute(
                        "UPDATE memories SET use_count=use_count+1, last_used_at=? WHERE id=?", (now, m.id)
                    )
        return hits

    # ---------------------------------------------------------------- helpers

    async def _embed(self, text: str, kind: str = "document") -> np.ndarray | None:
        if self.embedder is None:
            return None
        try:
            return (await self.embedder.embed([text], kind))[0].astype(np.float32)  # type: ignore[arg-type]
        except Exception as e:
            log.warning("memory embedding failed: %s", e)
            return None

    async def _embed_stale(self) -> None:
        """Embed the memories whose vector is missing or comes from another model (the configured model
        changed, an earlier embedding failed, a secret was masked). Called once a query was embedded."""
        if not self._stale or self.embedder is None:
            return
        async with self._embedding:
            if not self._stale:
                return
            self._stale = False  # (a write meanwhile sets it again)
            # Only rows this store may read: another project's memories are its own to embed (with its
            # pack's redaction and its embedder), never this one's.
            rows = self.db.query(
                "SELECT id, content FROM memories WHERE (embedding IS NULL OR embedding_model IS NOT ?)"
                f" AND {self._visible_sql()}",
                (self.embedder.name, *self._visible_params()),
            )
            for i in range(0, len(rows), 64):
                batch = rows[i : i + 64]
                try:
                    vecs = await self.embedder.embed(
                        [self._clean(self.guard.mask(r["content"])) for r in batch], "document"
                    )
                except Exception as e:
                    log.warning("memory embedding failed (%s); keyword search still works", e)
                    self._stale = True  # (tried again by the next search)
                    return
                with self.db.tx() as c:
                    for r, v in zip(batch, vecs, strict=True):
                        c.execute(
                            "UPDATE memories SET embedding=?, embedding_model=? WHERE id=?",
                            (np.asarray(v, np.float32).tobytes(), self.embedder.name, r["id"]),
                        )

    async def _near_duplicate(self, content: str, emb: np.ndarray | None, scope: str) -> Memory | None:
        for m, _ in await self.search(content, 3):
            if m.scope != scope or m.kind == "episode":
                continue
            if _jaccard(m.content, content) >= 0.8:
                return m
            if emb is not None and self.embedder is not None:
                row = self.db.one(
                    "SELECT embedding FROM memories WHERE id=? AND embedding_model=?",
                    (m.id, self.embedder.name),
                )
                if row and row["embedding"]:
                    v = np.frombuffer(row["embedding"], np.float32)
                    if v.shape == emb.shape and float(v @ emb) >= 0.93:
                        return m
        return None

    # ---------------------------------------------------------------- extraction

    async def extract(
        self, provider: Provider, model: str, messages: builtins.list[Message], session_id: str
    ) -> builtins.list[str]:
        """Review recent turns and apply add/update/delete operations. Returns a change log; raises
        ExtractionError when the model's answer can't be used."""
        excerpt = self._clean(self.guard.mask(render_excerpt(messages)))  # nor what the pack redacts
        if len(excerpt) < 200:
            return []
        related = await self.search(excerpt[-3000:], 12)
        existing = "\n".join(m.render() for m, _ in related) or "(none)"
        prompt = (
            f"<existing-memories>\n{existing}\n</existing-memories>\n\n"
            f"<conversation>\n{excerpt}\n</conversation>\n\nReturn the memory operations."
        )
        req = ModelRequest(
            model=model,
            system=[{"type": "text", "text": MEMORY_EXTRACTION_PROMPT}],
            messages=[user_message(prompt)],
            max_tokens=4000,
            effort="low",
            output_schema=EXTRACTION_SCHEMA,
            cache=False,
            allow_fallbacks=False,
            purpose="memory",
        )
        resp = await complete(provider, req)
        text = "".join(b.get("text", "") for b in resp.content if b.get("type") == "text")
        ops = _operations(text)
        if ops is None:
            raise ExtractionError("the memory extractor's answer was not the JSON it was asked for")
        visible = {m.id for m, _ in related}
        changes: builtins.list[str] = []
        for op in ops[:20]:
            try:
                if op["op"] == "add":
                    mid, created = await self.add(
                        op["content"],
                        kind=op["kind"],
                        scope=op["scope"],
                        importance=op["importance"],
                        source_session=session_id,
                    )
                    changes.append(f"{'+' if created else '~'} #{mid} {op['content']}")
                elif op["op"] == "update" and op.get("id") in visible:
                    content = self._clean(op["content"])
                    self.guard.check(content)  # (before its text goes to an embedding API)
                    if self.update(
                        int(op["id"]),
                        content=content,
                        importance=op["importance"],
                        embedding=await self._embed(content),
                    ):
                        changes.append(f"~ #{op['id']} {op['content']}")
                elif op["op"] == "delete" and op.get("id") in visible:
                    if self.delete(int(op["id"])):
                        changes.append(f"- #{op['id']}")
            except (KeyError, ValueError, TypeError) as e:
                log.info("skipping memory op %s: %s", op, e)
        return changes


def _valid_operation(op: Any) -> bool:
    """Whether ``op`` has the shape EXTRACTION_SCHEMA asks for (whether it may be applied is decided later)."""
    if not isinstance(op, dict) or not EXTRACTION_FIELDS <= op.keys():
        return False
    mid, importance = op["id"], op["importance"]
    return (
        op["op"] in ("add", "update", "delete")
        and (mid is None or (isinstance(mid, int) and not isinstance(mid, bool)))
        and (op["op"] == "add" or mid is not None)
        and isinstance(op["content"], str)
        and op["kind"] in ("preference", "fact", "procedure")
        and op["scope"] in ("user", "project")
        and isinstance(importance, int)
        and not isinstance(importance, bool)
    )


def _operations(text: str) -> list[dict[str, Any]] | None:
    """The ``operations`` list from the extractor's answer, also when wrapped in a code fence (common in
    JSON mode without a schema); None unless it is there and every operation has the expected shape."""
    candidates = [text.strip()]
    if (m := re.search(r"\{.*\}", text, re.S)) is not None:
        candidates.append(m.group(0))
    for c in candidates:
        try:
            data = json.loads(c)
        except ValueError:
            continue
        ops = data.get("operations") if isinstance(data, dict) else None
        if isinstance(ops, list) and all(_valid_operation(op) for op in ops):
            return ops
    return None


def _jaccard(a: str, b: str) -> float:
    sa, sb = set(terms(a)), set(terms(b))
    return len(sa & sb) / max(1, len(sa | sb))


def render_excerpt(messages: builtins.list[Message], limit: int = 14_000) -> str:
    """Conversation text for the extractor: user/assistant prose, tool calls in brief."""
    lines: builtins.list[str] = []
    for m in messages:
        role = m.get("role")
        for b in blocks(m):
            t = b.get("type")
            if t == "text":
                txt = b["text"]
                if txt.startswith(
                    ("<recalled-memories>", "<system-reminder>", "<hook-context>", "<workspace ")
                ):
                    continue
                lines.append(f"{'User' if role == 'user' else 'Assistant'}: {txt.strip()[:2000]}")
            elif t == "tool_use":
                lines.append(
                    f"(assistant called {b.get('name')} {json.dumps(b.get('input', {}), ensure_ascii=False)[:200]})"
                )
    text = "\n".join(lines)
    return text[-limit:]
