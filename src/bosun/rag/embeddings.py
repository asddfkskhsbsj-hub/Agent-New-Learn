"""Embedding providers (all return L2-normalised float32 matrices).

* ``voyage`` - Voyage AI's REST API (Anthropic's recommended embeddings partner).
* ``openai-compatible`` - any ``/v1/embeddings`` server: OpenAI, Ollama, vLLM, LM Studio...
* ``fastembed`` - local ONNX models, no API key (optional dependency).
* ``hash`` - deterministic feature hashing: no semantics beyond shared words, but
  dependency-free and reproducible (tests, air-gapped smoke runs).

``auto`` picks the first available in that order and otherwise returns None, in
which case retrieval is BM25-only (still good for code and exact terms).
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import logging
import os
import re
from collections.abc import Callable
from typing import Literal, Protocol

import httpx2
import numpy as np

from bosun.config import RagConfig

log = logging.getLogger(__name__)
Kind = Literal["document", "query"]


class Embedder(Protocol):
    name: str

    async def embed(self, texts: list[str], kind: Kind) -> np.ndarray: ...


def _normalize(m: np.ndarray) -> np.ndarray:
    m = np.asarray(m, dtype=np.float32)
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return m / norms


class HttpEmbedder:
    """OpenAI-style embeddings endpoint (Voyage uses the same response shape)."""

    def __init__(
        self, *, base_url: str, model: str, api_key: str | None, voyage: bool = False, batch: int = 96
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.voyage = voyage
        self.batch = batch
        self.name = f"{'voyage' if voyage else 'openai-compatible'}:{model}"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx2.AsyncClient(headers=headers, timeout=60)

    async def embed(self, texts: list[str], kind: Kind) -> np.ndarray:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch):
            body: dict[str, object] = {
                "model": self.model,
                "input": [t[:24_000] or " " for t in texts[i : i + self.batch]],
            }
            if self.voyage:
                body["input_type"] = kind
            for attempt in range(4):
                r = await self._client.post(f"{self.base_url}/embeddings", json=body)
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                    await asyncio.sleep(2**attempt)
                    continue
                r.raise_for_status()
                break
            data = sorted(r.json()["data"], key=lambda d: d["index"])
            out += [d["embedding"] for d in data]
        return _normalize(np.array(out))

    async def aclose(self) -> None:
        await self._client.aclose()


class FastEmbedder:
    def __init__(self, model: str) -> None:
        from fastembed import TextEmbedding  # optional dependency

        self.model = TextEmbedding(model_name=model)
        self.name = f"fastembed:{model}"

    async def embed(self, texts: list[str], kind: Kind) -> np.ndarray:
        prefix = "query: " if kind == "query" else ""
        vecs = await asyncio.to_thread(lambda: list(self.model.embed([prefix + t for t in texts])))
        return _normalize(np.array(vecs))


class HashEmbedder:
    """Feature hashing over word unigrams/bigrams and character trigrams."""

    def __init__(self, dim: int = 768) -> None:
        self.dim = dim
        self.name = f"hash:{dim}"

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, dtype=np.float32)
        words = re.findall(r"[a-z0-9_]+", text.lower())
        feats = words + [f"{a} {b}" for a, b in itertools.pairwise(words)]
        for w in words:
            padded = f"#{w}#"
            feats += [padded[i : i + 3] for i in range(len(padded) - 2)]
        for f in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            v[h % self.dim] += 1.0 if (h >> 63) & 1 else -1.0
        return v

    async def embed(self, texts: list[str], kind: Kind) -> np.ndarray:
        return _normalize(np.stack([self._vec(t) for t in texts]) if texts else np.zeros((0, self.dim)))


def make_embedder(
    cfg: RagConfig, lookup: Callable[[str], str | None] | None = None, *, local_only: bool = False
) -> Embedder | None:
    """``lookup`` resolves API keys (default ``os.environ``; the runtime adds ``.env`` files).
    ``local_only``: "auto" picks no remote service (bosun.residency: a pack whose data stays here)."""
    from bosun.residency import is_local

    get = lookup or os.environ.get
    choice = cfg.embeddings
    remote_ok = not (local_only and choice == "auto")
    try:
        if choice in ("voyage", "auto") and remote_ok and (voyage_key := get("VOYAGE_API_KEY")):
            return HttpEmbedder(
                base_url="https://api.voyageai.com/v1",
                model=cfg.embedding_model or "voyage-4",
                api_key=voyage_key,
                voyage=True,
            )
        if choice == "openai-compatible" or (
            choice == "auto" and cfg.embedding_base_url and (remote_ok or is_local(cfg.embedding_base_url))
        ):
            base = cfg.embedding_base_url or "https://api.openai.com/v1"
            key = get("BOSUN_EMBEDDINGS_API_KEY") or get("OPENAI_API_KEY")
            return HttpEmbedder(
                base_url=base, model=cfg.embedding_model or "text-embedding-3-small", api_key=key
            )
        if choice in ("fastembed", "auto"):
            try:
                return FastEmbedder(cfg.embedding_model or "BAAI/bge-small-en-v1.5")
            except ImportError:
                if choice == "fastembed":
                    log.warning("fastembed is not installed: pip install 'bosun-agent[local-embeddings]'")
        if choice == "hash":
            return HashEmbedder()
    except Exception as e:  # never let embeddings block startup
        log.warning("embedding provider unavailable (%s); using keyword search only", e)
    return None
