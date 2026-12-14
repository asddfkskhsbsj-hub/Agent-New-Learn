"""Optional second retrieval stage: a reranker re-scores the best candidates.

BM25 and vector search each score a passage without reading it next to the query; a reranker (a
cross-encoder) reads the two together and orders the candidates by how well the passage answers it,
which usually moves the right passage to the top. It is off by default: it is a paid API call per search,
and the candidate passages are sent to the reranking service.

* ``voyage`` - Voyage AI's ``/v1/rerank`` (``VOYAGE_API_KEY``, the key embeddings use).
* ``http`` - any endpoint with the same shape (query, documents, model, top_k in; index and
  relevance_score out, as ``data`` or ``results``): Cohere-, Jina- and vLLM-style rerank servers.
  ``BOSUN_RERANK_API_KEY`` is sent as a bearer token when set.

A failed rerank never fails the search: the fused order is kept.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from typing import Any, Protocol

import httpx2

from bosun.config import RagConfig

log = logging.getLogger(__name__)
VOYAGE_URL = "https://api.voyageai.com/v1"
DEFAULT_VOYAGE_MODEL = "rerank-3-lite"
MAX_DOCUMENT_CHARS = 16_000  # per candidate: well inside any reranker's context, and bounded per call


class Reranker(Protocol):
    name: str

    async def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]: ...


class HttpReranker:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None,
        provider: str,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.name = f"{provider}:{model}"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx2.AsyncClient(headers=headers, timeout=30, transport=transport)

    async def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]:
        """(index into ``documents``, relevance) for the ``top_k`` most relevant, best first."""
        body = {
            "query": query,
            "documents": [d[:MAX_DOCUMENT_CHARS] or " " for d in documents],
            "model": self.model,
            "top_k": top_k,
            "truncation": True,
        }
        for attempt in range(3):
            r = await self._client.post(f"{self.base_url}/rerank", json=body)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                await asyncio.sleep(2**attempt)
                continue
            r.raise_for_status()
            break
        return _parse(r.json(), len(documents))

    async def aclose(self) -> None:
        await self._client.aclose()


def _parse(data: Any, n: int) -> list[tuple[int, float]]:
    items = data.get("data", data.get("results")) if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("the reranker's answer has no data or results list")
    out: list[tuple[int, float]] = []
    seen: set[int] = set()
    for it in items:
        idx, score = it.get("index"), it.get("relevance_score")
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < n and idx not in seen:
            if isinstance(score, int | float) and not isinstance(score, bool):
                out.append((idx, float(score)))
                seen.add(idx)
    out.sort(key=lambda t: t[1], reverse=True)
    return out


def make_reranker(cfg: RagConfig, lookup: Callable[[str], str | None] | None = None) -> Reranker | None:
    """``lookup`` resolves API keys (default ``os.environ``; the runtime adds ``.env`` files)."""
    get = lookup or os.environ.get
    if cfg.rerank == "voyage":
        if not (key := get("VOYAGE_API_KEY")):
            log.warning("rag.rerank = 'voyage' needs VOYAGE_API_KEY; searching without a reranker")
            return None
        return HttpReranker(
            base_url=VOYAGE_URL,
            model=cfg.rerank_model or DEFAULT_VOYAGE_MODEL,
            api_key=key,
            provider="voyage",
        )
    if cfg.rerank == "http":
        if not cfg.rerank_base_url or not cfg.rerank_model:
            log.warning("rag.rerank = 'http' needs rag.rerank_base_url and rag.rerank_model; not reranking")
            return None
        return HttpReranker(
            base_url=cfg.rerank_base_url,
            model=cfg.rerank_model,
            api_key=get("BOSUN_RERANK_API_KEY"),
            provider="http",
        )
    return None
