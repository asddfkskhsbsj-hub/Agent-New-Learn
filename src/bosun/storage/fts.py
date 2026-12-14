"""Text prepared for SQLite FTS5, so keyword search also works in Chinese, Japanese and Korean.

FTS5's ``unicode61`` tokenizer splits on spaces and punctuation, which these scripts don't put between
words: a whole run of Han characters becomes one token, and a search for a word inside it finds nothing.
So runs of CJK characters are indexed, and searched, as their overlapping two-character pieces (as
Lucene's CJK analyzer does): 死信队列 is indexed as 死信 信队 队列, and a search for 队列, or for the whole
phrase, matches. Two-character pieces cover the many two-character words; the pieces that span a word
boundary only add a little noise, which BM25's rarity weighting mostly absorbs. Other text is unchanged.

:func:`index_text` is registered on every connection as the SQL function ``rein_fts`` (see
``bosun.storage.db``), so migrations and triggers prepare text the same way the code does.
"""

from __future__ import annotations

import re

# Han (with its extensions and compatibility ideographs), kana (with half-width katakana) and Hangul.
_RANGES = (
    (0x3040, 0x30FF),  # hiragana, katakana
    (0x31F0, 0x31FF),  # katakana extensions
    (0x3400, 0x4DBF),  # Han extension A
    (0x4E00, 0x9FFF),  # Han
    (0xF900, 0xFAFF),  # Han compatibility
    (0xFF66, 0xFF9F),  # half-width katakana
    (0x1100, 0x11FF),  # Hangul jamo
    (0x3130, 0x318F),  # Hangul compatibility jamo
    (0xAC00, 0xD7AF),  # Hangul syllables
    (0x20000, 0x2EBEF),  # Han extensions B-F
    (0x30000, 0x323AF),  # Han extensions G-H
)
_CJK = "".join(f"{chr(a)}-{chr(b)}" for a, b in _RANGES)
_CJK_RUN = re.compile(f"[{_CJK}]+")
_TOKEN = re.compile(rf"[{_CJK}]+|(?:(?![{_CJK}])\w)+")

# English function words, and two-character pieces of Chinese question phrasing, that match everything.
STOPWORDS = frozenset(
    "a an the and or of to in on for is are was were be by with as at it this that from how what why "
    "when where which who does do can i you we our your my "
    "什么 怎么 么办 如何 为什 为何 哪些 哪个 是否 可以 这个 那个 我们 你们 他们 一个 没有 的是 是什 么是".split()
)


def _pieces(run: str) -> list[str]:
    return [run[i : i + 2] for i in range(len(run) - 1)] or [run]


def index_text(text: str | None) -> str:
    """``text`` with each CJK run replaced by its two-character pieces, separated by spaces."""
    if not text:
        return ""
    return _CJK_RUN.sub(lambda m: f" {' '.join(_pieces(m.group()))} ", text)


def terms(text: str) -> list[str]:
    """The search terms of ``text``, lowercased, in order, without repeats: words, and CJK pieces."""
    out: list[str] = []
    for m in _TOKEN.finditer(text.lower()):
        tok = m.group()
        out += _pieces(tok) if _CJK_RUN.fullmatch(tok) else [tok]
    return list(dict.fromkeys(out))


def match_query(text: str, limit: int = 48) -> str | None:
    """An FTS5 MATCH expression that finds any of the meaningful terms of ``text`` (None if there are none);
    BM25 then ranks the rows that match more of them, and rarer ones, first."""
    keep = [t for t in terms(text) if t not in STOPWORDS and (len(t) > 1 or _CJK_RUN.fullmatch(t))]
    return " OR ".join(f'"{t}"' for t in keep[:limit]) or None
