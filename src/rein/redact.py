"""Redaction: sensitive values are replaced before they reach the model.

A domain pack (or ``redact = [...]`` in the config) names the kinds to remove; tool results, their
previews and @-attached files pass through :class:`Redactor` before they enter the transcript or the UI.
Values are checked, not just pattern-matched, where a check exists: card numbers need a card brand's
prefix and length plus a valid Luhn digit, IBANs their mod-97 checksum. This lowers what leaves the
machine; it is not a guarantee: free-text names, addresses, and values without a recognisable shape pass
through, and a 16-digit identifier that happens to look like a card is redacted.

Every detector is linear in its input (each pattern can only start at the beginning of a run of the
characters it consumes, and its repetitions are bounded), so a hostile file can't stall a turn; the
tests time each one on adversarial input.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

Span = tuple[int, int]
Finder = Callable[[str], Iterator[Span]]


# ---------------------------------------------------------------------------- card numbers

_DIGIT_RUN = re.compile(r"(?<![0-9A-Za-z])\d+(?:[ \-.\u00a0\u2009]{1,2}\d+)*(?![0-9A-Za-z])")
_GROUP = re.compile(r"\d+")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _card_brand(d: str) -> bool:
    """Does ``d`` start and measure like a card of a real network?"""
    n = len(d)
    if d[0] == "4":
        return n in (13, 16, 19)  # Visa
    two, four, six = int(d[:2]), int(d[:4]), int(d[:6])
    if 51 <= two <= 55 or 2221 <= four <= 2720:
        return n == 16  # Mastercard
    if two in (34, 37):
        return n == 15  # American Express
    if four == 6011 or two == 65 or 644 <= int(d[:3]) <= 649 or 622126 <= six <= 622925:
        return 16 <= n <= 19  # Discover
    if two == 62:
        return 16 <= n <= 19  # UnionPay
    if 3528 <= four <= 3589:
        return 16 <= n <= 19  # JCB
    if two in (36, 38, 39) or 300 <= int(d[:3]) <= 305:
        return 14 <= n <= 19  # Diners Club
    return False


def _cards(text: str) -> Iterator[Span]:
    """Card numbers, as whole digit groups: ``4111 1111 1111 1111 12/27`` loses the card, keeps the
    expiry; ``qty 2 4111111111111111`` keeps the 2."""
    for run in _DIGIT_RUN.finditer(text):
        if len(run.group()) < 13:
            continue
        groups = [
            (m.start() + run.start(), m.end() + run.start(), m.group()) for m in _GROUP.finditer(run.group())
        ]
        i = 0
        while i < len(groups):
            best = None
            digits = ""
            for j in range(i, len(groups)):
                digits += groups[j][2]
                if len(digits) > 19:
                    break
                if len(digits) >= 13 and len(set(digits)) > 1 and _card_brand(digits) and _luhn(digits):
                    best = j
            if best is None:
                i += 1
                continue
            yield groups[i][0], groups[best][1]
            i = best + 1


# ---------------------------------------------------------------------------- key = value

# The key: a run of name characters (only from the run's start, so it is linear), then an optional
# closing quote (also an escaped one, inside JSON strings) and ":" or "=".
_KEY = re.compile(r"(?<![A-Za-z0-9_.\-])([A-Za-z0-9_.\-]{1,80})(?:\\?[\"'])?[ \t]*([:=])")
_SECRET_KEYS = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "apikey",
    "accesskey",
    "secretkey",
    "privatekey",
    "token",
    "credential",
    "credentials",
)
_LITERALS = {
    "none",
    "null",
    "nil",
    "true",
    "false",
    "undefined",
    "required",
    "optional",
    "string",
    "str",
    "bytes",
}
_CODE_IDENT = re.compile(
    r"[a-z_][a-z0-9_]*_[a-z0-9_]*|[a-z]+(?:[A-Z][a-z]+)+|[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_]\w*)+"
)
_UNQUOTED_END = re.compile(r"[\s\"',;)}\]>]")


def is_secret_name(key: str) -> bool:
    """PGPASSWORD, db.password, clientSecret, aws_secret_access_key, X-Api-Key, mysql_pwd, ..."""
    norm = re.sub(r"[_.\-]", "", key).lower()
    if norm in ("pwd", "oldpwd"):  # the shell's working directories
        return False
    return norm.endswith((*_SECRET_KEYS, "pwd"))


def _value(text: str, pos: int, key: str) -> Span | None:
    """Where the value after ``key =`` starts and ends, or None when it isn't a secret-looking value."""
    n = len(text)
    while pos < n and text[pos] in " \t":
        pos += 1
    if pos >= n or text[pos] in "=:\r\n":  # "==" is a comparison, a line break ends the pair
        return None
    quote = ""
    if text.startswith(('\\"', "\\'"), pos):
        quote = text[pos : pos + 2]
    elif text[pos] in "\"'`":
        quote = text[pos]
    if quote:
        start = pos + len(quote)
        line_end = text.find("\n", start)
        line_end = n if line_end == -1 else line_end
        end = text.find(quote, start, min(line_end, start + 500))
        end = min(line_end, start + 500) if end == -1 else end
        return (start, end) if end - start >= 4 else None
    m = _UNQUOTED_END.search(text, pos, min(n, pos + 500))
    end = m.start() if m else min(n, pos + 500)
    value = text[pos:end]
    if len(value) < 4 or value[0] in "$%{<@&*[(" or "(" in value or "{{" in value:
        return None  # a variable, template, reference, call or structure, not a literal secret
    after = text[end : end + 1]
    tail = key.lower().replace("-", "_").rsplit(".", 1)[-1]
    if (
        value.lower() in _LITERALS
        or value.lower() == tail
        or value.lower().endswith(("." + tail, "_" + tail))
        or after in ("(", "[")
        # an identifier (os.environ, user_password, dbPassword) is code; with a digit it is more likely a
        # value (hunter2.txt, s3cr3t_v2)
        or (_CODE_IDENT.fullmatch(value) and not any(ch.isdigit() for ch in value))
    ):
        return None  # code: self.api_key = api_key, password = os.environ.get(...), api_key=None
    return pos, end


def _assignments(text: str) -> Iterator[Span]:
    for m in _KEY.finditer(text):
        if is_secret_name(m.group(1)) and (span := _value(text, m.end(), m.group(1))) is not None:
            yield span


# ---------------------------------------------------------------------------- the kinds


@dataclass(frozen=True)
class Kind:
    find: Finder


def _regex(pattern: str, check: Callable[[str], bool] | None = None) -> Kind:
    """A kind from one pattern: the named group ``v`` is replaced when it matched, else the whole match."""
    rx = re.compile(pattern)
    has_v = "v" in rx.groupindex

    def find(text: str) -> Iterator[Span]:
        for m in rx.finditer(text):
            if check is not None and not check(m.group()):
                continue
            yield m.span("v") if has_v and m.group("v") is not None else m.span()

    return Kind(find)


LINE_MAX = 8192  # characters a pack's own pattern sees at once


def _per_line(pattern: str) -> Kind:
    """A pack's own pattern (checked by rein.regexsafe when the pack loaded), run one line at a time and
    on at most LINE_MAX characters at once, so its work grows with the text, whatever the pattern."""
    rx = re.compile(pattern)
    has_v = "v" in rx.groupindex

    def find(text: str) -> Iterator[Span]:
        start = 0
        n = len(text)
        while start < n:
            nl = text.find("\n", start, start + LINE_MAX)
            end = start + LINE_MAX if nl == -1 else nl + 1
            for m in rx.finditer(text, start, min(end, n)):
                yield m.span("v") if has_v and m.group("v") is not None else m.span()
            start = end

    return Kind(find)


def _iban(value: str) -> bool:
    s = re.sub(r"[\s-]", "", value).upper()
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1
    except ValueError:
        return False


def _ssn(value: str) -> bool:
    area, group, serial = re.split(r"[- ]", value)
    return area not in ("000", "666") and not area.startswith("9") and group != "00" and serial != "0000"


def _phone(value: str) -> bool:
    return 10 <= sum(c.isdigit() for c in value) <= 15


# A key body line (PEM wraps at 64, OpenSSH at 70, MIME at 76), maybe numbered by read_file.
_PEM_LINE = r"[ \t]*(?:\d+\t)?[A-Za-z0-9+/]{60,76}={0,2}[ \t]*\r?\n"

KINDS: dict[str, Kind] = {
    "card": Kind(_cards),
    "iban": _regex(
        r"(?i)(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?:[ -]?[A-Z0-9]{4}){2,7}(?:[ -]?[A-Z0-9]{1,4})?(?![A-Za-z0-9])",
        _iban,
    ),
    "ssn": _regex(r"(?<![\d-])\d{3}([- ])\d{2}\1\d{4}(?![\d-])", _ssn),
    "email": _regex(
        r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}"
        r"\.[A-Za-z]{2,24}(?![A-Za-z0-9-])"
    ),
    "phone": _regex(
        r"(?<![\w+.])(?:\+\d{1,3}[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w.])"
        r"|(?<![\w+])\+\d{1,3}(?:[ .-]\d{1,4}){2,5}(?![\w.])",
        _phone,
    ),
    # Credentials that show up in logs, environment dumps, shell history and config files.
    "secrets": _regex(
        # a private key, also cut off (a ranged read, truncated output): to its END line or the end
        r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z ]{0,40}PRIVATE KEY-----|[\s\S]*)"
        rf"|(?m:^(?:{_PEM_LINE}){{2,}})"  # a key body read without its BEGIN line
        r"|\bAKIA[0-9A-Z]{16}\b"
        r"|\bgh[pousr]_[A-Za-z0-9]{30,}\b"
        r"|\bgithub_pat_[A-Za-z0-9_]{40,}\b"
        r"|\bxox[abprs]-[A-Za-z0-9-]{10,}\b"
        r"|\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"
        r"|\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}\b"
        r"|\bAIza[0-9A-Za-z_-]{35}\b"
        r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
        # the password in scheme://user:password@host
        r"|(?i:\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@]{0,64}:(?P<v>[^\s/@]{1,128})@)"
        # Authorization: Bearer <token>, and --password <value> on a command line
        r"|(?i:(?<=bearer )[A-Za-z0-9._~+/=-]{12,})"
        r"|(?i:(?<=--password )|(?<=--passwd )|(?<=--token )|(?<=--secret ))[^\s\"'-][^\s\"']{3,}"
    ),
    # "password=...", "token: ..." and the like: the value only, the key stays readable.
    "assignments": Kind(_assignments),
}


WITHHELD = (
    "[{kind} withheld: this project's pack redacts personal data, which can't be checked for in images or "
    "documents. Ask the user for the text you need.]"
)


class Redactor:
    def __init__(
        self,
        kinds: Iterable[str] = (),
        patterns: Iterable[tuple[str, str]] = (),
        *,
        withhold_images: bool = False,
    ) -> None:
        self.rules: list[tuple[str, Kind]] = [(k, KINDS[k]) for k in dict.fromkeys(kinds) if k in KINDS]
        self.rules += [(name, _per_line(rx)) for name, rx in patterns]
        self.withhold_images = withhold_images

    def __bool__(self) -> bool:
        return bool(self.rules) or self.withhold_images

    def withholds(self, block: Any) -> str | None:
        """ "image" / "document" when this block must not reach the model, else None."""
        if not self.withhold_images or not isinstance(block, dict):
            return None
        kind = block.get("type")
        return kind if kind in ("image", "document") else None

    @property
    def names(self) -> list[str]:
        return [n for n, _ in self.rules]

    def text(self, text: str) -> tuple[str, Counter[str]]:
        counts: Counter[str] = Counter()
        for name, kind in self.rules:
            spans = [s for s in kind.find(text) if s[1] > s[0]]
            if not spans:
                continue
            out, last = [], 0
            for start, end in spans:
                if start < last:  # overlapping finds: the earlier one already covers it
                    continue
                out += [text[last:start], f"[redacted:{name}]"]
                last = end
                counts[name] += 1
            text = "".join(out) + text[last:]
        return text, counts

    def value(self, value: Any) -> tuple[Any, Counter[str]]:
        """Every string inside a JSON-like value (a tool's input), redacted in place of its text."""
        if isinstance(value, str):
            return self.text(value)
        total: Counter[str] = Counter()
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in value.items():
                out[k], c = self.value(v)
                total += c
            return out, total
        if isinstance(value, list):
            items = []
            for v in value:
                r, c = self.value(v)
                items.append(r)
                total += c
            return items, total
        return value, total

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
            elif (kind := self.withholds(b)) is not None:
                total[kind] += 1
                out.append({"type": "text", "text": WITHHELD.format(kind=kind)})
            else:
                out.append(b)
        return out, total


def describe(counts: Counter[str]) -> str:
    """ "2 card, 1 email" """
    return ", ".join(f"{n} {k}" for k, n in counts.most_common())
