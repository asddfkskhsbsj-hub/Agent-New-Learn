"""Nearest-neighbour search over chunk embeddings.

``exact`` (the default) scores every vector: a matrix product over a cached float32 matrix, a few
milliseconds per search for a project's documents (about 30 ms at 100,000 chunks of 1,024 dimensions,
measured), never missing a match; the cost that grows is memory, 4 bytes per dimension per chunk.

``ann`` builds an HNSW graph with usearch (``pip install 'bosun-agent[ann]'``): searches take well under
a millisecond at any size and vectors are stored as float16, at the price of a build (about 15 s per
100,000 chunks) and of approximation. The graph is tuned so that it finds 99.8% of the 40 exact nearest
neighbours at 100,000 chunks (measured on clustered 1,024-dimension vectors), and BM25 runs alongside it
either way. The graph is saved next to the knowledge base and loaded again only if it was built from the
same vectors and its bytes are the ones bosun wrote (a repository can't hand bosun a crafted index file).
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from pathlib import Path
from typing import Any, Protocol

import numpy as np

log = logging.getLogger(__name__)

CONNECTIVITY = 16
EXPANSION_ADD = 128
EXPANSION_SEARCH = 512


class VectorIndex(Protocol):
    def search(self, query: np.ndarray, n: int) -> list[tuple[int, float]]: ...


def ann_available() -> bool:
    try:
        import usearch.index  # noqa: F401
    except ImportError:
        return False
    return True


class ExactIndex:
    def __init__(self, ids: np.ndarray, matrix: np.ndarray) -> None:
        self.ids, self.matrix = ids, matrix

    def search(self, query: np.ndarray, n: int) -> list[tuple[int, float]]:
        """(chunk id, cosine similarity) of the ``n`` nearest, best first."""
        if len(self.ids) == 0 or query.shape[0] != self.matrix.shape[1]:
            return []
        scores = self.matrix @ query
        n = min(n, len(scores))
        top = np.argpartition(-scores, n - 1)[:n]  # (linear; only the n best are sorted)
        top = top[np.argsort(-scores[top])]
        return [(int(self.ids[i]), float(scores[i])) for i in top]


class AnnIndex:
    def __init__(self, index: Any) -> None:
        self.index = index

    @classmethod
    def build(cls, ids: np.ndarray, matrix: np.ndarray) -> AnnIndex:
        from usearch.index import Index

        index = Index(
            ndim=matrix.shape[1],
            metric="cos",
            dtype="f16",
            connectivity=CONNECTIVITY,
            expansion_add=EXPANSION_ADD,
            expansion_search=EXPANSION_SEARCH,
        )
        index.add(ids.astype(np.uint64), matrix)
        return cls(index)

    @classmethod
    def load(cls, path: Path, sha256: str) -> AnnIndex | None:
        """The index saved at ``path``, if its bytes hash to ``sha256``; else None."""
        from usearch.index import Index

        try:
            data = path.read_bytes()
        except OSError:
            return None
        if hashlib.sha256(data).hexdigest() != sha256:
            log.info("not loading %s: it is not the index bosun saved; rebuilding", path)
            return None
        try:
            # The bytes that were checked, not the file again; the search breadth isn't saved with it.
            index = Index.restore(data, expansion_search=EXPANSION_SEARCH)
        except Exception as e:
            log.warning("cannot load %s (%s); rebuilding", path, e)
            return None
        return None if index is None else cls(index)

    def save(self, path: Path) -> str:
        """Save to ``path``; returns the file's SHA-256."""
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")  # (a name nothing can have planted)
        self.index.save(str(tmp))
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
        tmp.replace(path)
        return digest

    def search(self, query: np.ndarray, n: int) -> list[tuple[int, float]]:
        if query.shape[0] != self.index.ndim or len(self.index) == 0:
            return []
        m = self.index.search(query.astype(np.float32), min(n, len(self.index)))
        return [(int(k), 1.0 - float(d)) for k, d in zip(m.keys, m.distances, strict=True)]
