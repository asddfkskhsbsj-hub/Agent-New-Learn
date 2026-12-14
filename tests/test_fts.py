"""Text prepared for full-text search: Chinese, Japanese and Korean as two-character pieces."""

from __future__ import annotations

import time

from bosun.storage.db import Database
from bosun.storage.fts import index_text, match_query, terms


def test_cjk_runs_are_indexed_as_overlapping_pieces_and_other_text_is_kept() -> None:
    assert index_text("死信队列 grows") == " 死信 信队 队列  grows"
    assert index_text("税") == " 税 "
    assert index_text("API密钥 rotation") == "API 密钥  rotation"
    assert index_text("") == "" and index_text(None) == ""


def test_queries_match_any_meaningful_term_and_are_safe() -> None:
    assert match_query('what is "the" retry-policy? DROP TABLE') == '"retry" OR "policy" OR "drop" OR "table"'
    assert match_query("税务服务失败怎么办") == '"税务" OR "务服" OR "服务" OR "务失" OR "失败" OR "败怎"'
    assert match_query("再試行 + backoff") == '"再試" OR "試行" OR "backoff"'
    assert match_query("?? !! 怎么") is None
    assert terms("Retry RETRY 重试 重试") == ["retry", "重试"]


def test_the_database_prepares_text_the_same_way() -> None:
    db = Database(":memory:")
    try:
        assert db.one("SELECT rein_fts(?) AS t", ("死信队列",))["t"] == index_text("死信队列")
    finally:
        db.close()


def test_preparing_text_is_linear() -> None:
    for text in ("死" * 200_000, "a死" * 100_000, "a" * 200_000, "死 " * 100_000):
        t0 = time.perf_counter()
        index_text(text)
        match_query(text)
        assert time.perf_counter() - t0 < 2
