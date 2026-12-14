"""What long-term memory never keeps: credentials.

A memory outlives its conversation: it is recalled into later ones (a user-scope memory in every
project), placed in the system prompt when it is important, and listed in ``/memory`` and the web UI.
A secret that got in would leak far from where it was typed, so what may be stored is decided by
structural checks, not by the judgment of the model that proposes the memory:

1. bosun's credential detectors (``bosun.redact``): key and token formats, private keys, JWTs, the
   password in ``scheme://user:password@host``, ``Bearer`` tokens and ``password=...`` assignments;
2. a credential stated in prose: "the staging password is hunter2!", "API key: ...", "密码是 ...",
   when the value looks like one (a digit, a symbol or mixed case; never a plain word);
3. random-looking tokens: 24+ letters, digits, ``_`` and ``-`` with upper and lower case, digits and
   high entropy, as generated keys are (hex hashes, UUIDs and identifiers are not);
4. the exact values bosun itself holds: provider keys and secret-named variables of the environment and
   its ``.env`` files.

Every check is linear in its input. A match makes a write fail (``check``); text that is stored anyway
(a session summary) and everything read back is masked (``mask``), so a secret that is already stored
doesn't reach the model or the screen.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterator

from bosun.redact import KINDS

Span = tuple[int, int]
MASK = "[secret withheld]"
_KNOWN_MIN = 8  # shorter values ("true", a port) would match ordinary text

_STATED = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?P<k>pass(?:word|phrase|code|wd)?|pwd|pin|secret|token|credentials?|"
    r"(?:api|access|secret|private)[ _-]?key)"
    r"(?:[ \t]+[A-Za-z0-9_'-]{1,20}){0,3}?[ \t]*(?:\bis\b|\bwas\b|\bare\b|=|:|\bset to\b)[ \t]*[\"'`]?"
    r"(?P<v>[^\s\"'`\[][^\s\"'`]{5,127})"  # (not "[": a placeholder such as [secret withheld])
    r"|(?P<j>密码|口令|密钥|秘钥|令牌|凭据|凭证|パスワード|비밀번호)[^\n]{0,8}?(?:是|为|為|：|:|=|は|는)[ \t]*"
    r"(?P<w>[^\s，。,;；\[][^\s，。,;；]{5,127})"
)
# Only after these may a value be all digits: a PIN is, and so is a token budget.
_DIGITS_OK = ("pass", "pin", "pwd", "密码", "口令", "パスワード", "비밀번호")
_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{24,256}(?![A-Za-z0-9_-])")
_TRAILING = ".,;:!?)]}"  # punctuation after a stated value is prose, not part of it


def _looks_like_a_value(v: str, keyword: str) -> bool:
    if len(v) < 6:
        return False
    if v.isdigit():
        return keyword.lower().startswith(_DIGITS_OK)
    return (
        any(c.isdigit() for c in v)
        or not v.isalnum()
        or (any(c.isupper() for c in v[1:]) and any(c.islower() for c in v))
    )


def _random_looking(tok: str) -> bool:
    upper = sum(c.isupper() for c in tok)
    lower = sum(c.islower() for c in tok)
    digits = sum(c.isdigit() for c in tok)
    if upper < 2 or lower < 2 or digits < 2:
        return False
    n = len(tok)
    entropy = -sum(k / n * math.log2(k / n) for k in Counter(tok).values())
    return entropy >= 4.0


class SecretGuard:
    def __init__(self, known: Callable[[], Collection[str]] | None = None) -> None:
        self._known = known

    def _known_values(self) -> list[str]:
        if self._known is None:
            return []
        return sorted({v for v in self._known() if len(v) >= _KNOWN_MIN}, key=len, reverse=True)

    def _spans(self, text: str) -> Iterator[Span]:
        for name in ("secrets", "assignments"):
            yield from KINDS[name].find(text)
        for m in _STATED.finditer(text):
            g, k = ("v", "k") if m.group("v") is not None else ("w", "j")
            value = m.group(g).rstrip(_TRAILING)
            if _looks_like_a_value(value, m.group(k)):
                yield m.start(g), m.start(g) + len(value)
        for m in _TOKEN.finditer(text):
            if _random_looking(m.group()):
                yield m.span()
        for value in self._known_values():
            start = text.find(value)
            while start != -1:
                yield start, start + len(value)
                start = text.find(value, start + len(value))

    def find(self, text: str) -> list[Span]:
        """The secret spans of ``text``, sorted and merged."""
        out: list[Span] = []
        for s, e in sorted(sp for sp in self._spans(text) if sp[1] > sp[0]):
            if out and s <= out[-1][1]:
                out[-1] = (out[-1][0], max(out[-1][1], e))
            else:
                out.append((s, e))
        return out

    def check(self, text: str) -> None:
        """ValueError when ``text`` holds a secret."""
        if self.find(text):
            raise ValueError(
                "refusing to store something that looks like a secret (a key, token or password); "
                "keep credentials in .env files or a secret manager"
            )

    def mask(self, text: str) -> str:
        spans = self.find(text)
        if not spans:
            return text
        out, last = [], 0
        for s, e in spans:
            out += [text[last:s], MASK]
            last = e
        return "".join(out) + text[last:]
