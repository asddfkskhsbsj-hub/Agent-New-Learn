"""Redaction: sensitive values are replaced before they reach the model.

A domain pack (or ``redact = [...]`` in the config) names the kinds to remove; tool results and, by
default, @-attached files pass through :class:`Redactor` before they enter the transcript. Values are
checked, not just pattern-matched, where a check exists (Luhn for card numbers, mod-97 for IBANs), so
order numbers and timestamps survive. This lowers what leaves the machine; it is not a guarantee:
free-text names, addresses and anything without a recognisable shape pass through.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

Check = Callable[[str], bool]


def _luhn(value: str) -> bool:
    digits = [int(c) for c in value if c.isdigit()]
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _iban(value: str) -> bool:
    s = re.sub(r"\s", "", value).upper()
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1
    except ValueError:
        return False


def _ssn(value: str) -> bool:
    area, group, serial = value.split("-")
    return area not in ("000", "666") and not area.startswith("9") and group != "00" and serial != "0000"


@dataclass(frozen=True)
class Kind:
    pattern: re.Pattern[str]
    check: Check | None = None
    group: int = 0  # which group holds the value (the rest of the match is kept)


KINDS: dict[str, Kind] = {
    "card": Kind(re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"), _luhn),
    "iban": Kind(re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b"), _iban),
    "ssn": Kind(re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), _ssn),
    "email": Kind(re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")),
    "phone": Kind(re.compile(r"(?<![\w+])(?:\+\d{1,3}[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\w)")),
    # Credentials that show up in logs, environment dumps and config files.
    "secrets": Kind(
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
            r"|\bAKIA[0-9A-Z]{16}\b"
            r"|\bgh[pousr]_[A-Za-z0-9]{30,}\b"
            r"|\bgithub_pat_[A-Za-z0-9_]{40,}\b"
            r"|\bxox[abprs]-[A-Za-z0-9-]{10,}\b"
            r"|\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"
            r"|\bAIza[0-9A-Za-z_-]{35}\b"
            r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
        )
    ),
    # "password=...", "token: ..." and the like: the value only, the key stays readable.
    "assignments": Kind(
        re.compile(
            # DATABASE_PASSWORD=..., db.password: ..., "api_key": "..." (a prefix and quotes allowed)
            r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_.-])*"
            r"(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token)"
            r"[\"']?\s*[:=]\s*[\"']?([^\s\"',;]{6,})"
        ),
        group=1,
    ),
}


class Redactor:
    def __init__(self, kinds: Iterable[str] = (), patterns: Iterable[tuple[str, str]] = ()) -> None:
        self.rules: list[tuple[str, Kind]] = [(k, KINDS[k]) for k in dict.fromkeys(kinds) if k in KINDS]
        self.rules += [(name, Kind(re.compile(rx))) for name, rx in patterns]

    def __bool__(self) -> bool:
        return bool(self.rules)

    @property
    def names(self) -> list[str]:
        return [n for n, _ in self.rules]

    def text(self, text: str) -> tuple[str, Counter[str]]:
        counts: Counter[str] = Counter()
        for name, kind in self.rules:

            def sub(m: re.Match[str], name: str = name, kind: Kind = kind) -> str:
                value = m.group(kind.group)
                if value is None or (kind.check is not None and not kind.check(value)):
                    return m.group(0)
                counts[name] += 1
                if kind.group == 0:
                    return f"[redacted:{name}]"
                start, end = m.span(kind.group)
                base = m.start(0)
                whole = m.group(0)
                return whole[: start - base] + f"[redacted:{name}]" + whole[end - base :]

            text = kind.pattern.sub(sub, text)
        return text, counts

    def content(self, content: Any) -> tuple[Any, Counter[str]]:
        """A tool result's content: a string, or blocks whose text (and search results) are redacted."""
        if isinstance(content, str):
            return self.text(content)
        total: Counter[str] = Counter()
        out = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                t, c = self.text(b["text"])
                total += c
                out.append({**b, "text": t})
            elif isinstance(b, dict) and b.get("type") == "search_result":
                inner, c = self.content(b.get("content") or [])
                total += c
                out.append({**b, "content": inner})
            else:
                out.append(b)
        return out, total


def describe(counts: Counter[str]) -> str:
    """ "2 card, 1 email" """
    return ", ".join(f"{n} {k}" for k, n in counts.most_common())
