"""Redaction: sensitive values are replaced before they reach the model.

A domain pack (or ``redact = [...]`` in the config) names the kinds to remove; tool results, their
previews and @-attached files pass through :class:`Redactor` before they enter the transcript or the UI.
Values are checked, not just pattern-matched, where a check exists: card numbers need a card brand's
prefix and length plus a valid Luhn digit, IBANs their mod-97 checksum. This lowers what leaves the
machine; it is not a guarantee: names nothing marks as names, and values without a recognisable shape,
pass through, and a 16-digit identifier that happens to look like a card is redacted.

Every detector is linear in its input (each pattern can only start at the beginning of a run of the
characters it consumes, and its repetitions are bounded), so a hostile file can't stall a turn; the
tests time each one on adversarial input.
"""

from __future__ import annotations

import fnmatch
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
    """A pack's own pattern (checked by bosun.regexsafe when the pack loaded), run one line at a time and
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

# ---------------------------------------------------------------------------- columns of a table
#
# Value patterns can't see that "A1234567" is a record number or "Jane Doe" a name when the label is in
# a table's header rather than next to the value, which is how exports look. A column rule names header
# cells (globs, e.g. "mrn", "patient_name", "address*"); in the rows under such a header, the cells of
# those columns are redacted. Tables are CSV, TSV, semicolon- or pipe-separated text (double-quoted cells
# may contain the separator), Markdown tables (sql_query's results) and read_file's numbered lines. A
# table ends at the first line that doesn't split into the header's number of cells (a blank line, a
# ragged row); rows read without their header (a ranged read) are not recognized.

_LINE_NO = re.compile(r" {0,12}\d{1,12}\t")  # read_file's line-number prefix
_MD_SEPARATOR = re.compile(r"\|[ :|-]*-[ :|-]*\|?[ \t]*$")
_HEADER_CELL_MAX = 64
_MAX_COLUMNS = 4096  # wider rows are not tables (each row's cell list is bounded by this)
_SEPARATORS = ("\t", ",", ";", "|")


def _trim(text: str, a: int, b: int) -> Span:
    while a < b and text[a] in " \t":
        a += 1
    while b > a and text[b - 1] in " \t":
        b -= 1
    if b - a >= 2 and text[a] == '"' and text[b - 1] == '"':
        a, b = a + 1, b - 1
    return a, b


def _cell_spans(text: str, start: int, end: int, sep: str, quotes: bool) -> list[Span] | None:
    """The cells of ``text[start:end]`` split at ``sep`` (not inside double quotes when ``quotes``), or
    None when there are more than _MAX_COLUMNS."""
    raw: list[Span] = []
    if not quotes or '"' not in text[start:end]:
        a = start
        while (i := text.find(sep, a, end)) != -1:
            raw.append((a, i))
            a = i + 1
            if len(raw) > _MAX_COLUMNS:
                return None
        raw.append((a, end))
    else:
        a, in_quotes = start, False
        for i in range(start, end):
            ch = text[i]
            if ch == '"':
                in_quotes = not in_quotes
            elif ch == sep and not in_quotes:
                raw.append((a, i))
                a = i + 1
                if len(raw) > _MAX_COLUMNS:
                    return None
        raw.append((a, end))
    return [_trim(text, a, b) for a, b in raw]


def _row(text: str, start: int, end: int, sep: str, markdown: bool) -> list[Span] | None:
    if markdown:
        body_end = end
        while body_end > start and text[body_end - 1] in " \t":
            body_end -= 1
        if body_end - start < 2 or text[start] != "|" or text[body_end - 1] != "|":
            return None
        return _cell_spans(text, start + 1, body_end - 1, "|", quotes=False)
    return _cell_spans(text, start, end, sep, quotes=True)


def _header_name(text: str, span: Span) -> str:
    return re.sub(r"[ .-]", "_", text[span[0] : span[1]].strip().lower())


def _regular_cells(
    text: str, start: int, end: int, sep: str, markdown: bool, width: int, wanted: list[int]
) -> list[Span] | None:
    """The cells ``wanted`` (ascending indexes) of a row that has exactly ``width`` cells and needs no quote
    handling, found without splitting the whole row; None when the row needs _row's full split."""
    if markdown:
        while end > start and text[end - 1] in " \t":
            end -= 1
        if end - start < 2 or text[start] != "|" or text[end - 1] != "|":
            return None
        start, end = start + 1, end - 1
    elif text.find('"', start, end) != -1:
        return None
    if text.count(sep, start, end) != width - 1:
        return None
    out: list[Span] = []
    a, j = start, 0
    for k in wanted:
        while j < k:
            a = text.find(sep, a, end) + 1
            j += 1
        b = text.find(sep, a, end)
        out.append(_trim(text, a, end if b == -1 else b))
    return out


def _literal_hint(names: list[str]) -> re.Pattern[str] | None:
    """A pattern for a literal that every header cell matching one of ``names`` contains (the longest
    run of letters and digits of each glob), so that text without one can be skipped; None when a glob
    has no such run (``*``) or uses syntax beyond ``*`` and ``?``."""
    pieces = set()
    for name in names:
        if re.fullmatch(r"[a-z0-9_*? .-]+", name) is None:
            return None
        piece = max(re.split(r"[^a-z0-9]+", name), key=len)
        if not piece:
            return None
        pieces.add(piece)
    return re.compile("|".join(map(re.escape, sorted(pieces))), re.IGNORECASE) if pieces else None


# Structured fields: `"key": value` (JSON, JSON Lines) and `key: value` / `key = value` at a line's start
# (YAML, INI, .env). A key is matched like a table header, with camelCase read as snake_case (FHIR's
# birthDate, postalCode). Bounded: a key is at most 60 characters, a value is looked for within 2,000.
_JSON_KEY = re.compile(r'"([^"\\\n]{1,60})"[ \t]*:[ \t]*')
_LINE_KEY = re.compile(r"^[ \t]*(?:-[ \t]+)?([A-Za-z_][\w.\-]{0,59})[ \t]*[:=][ \t]*", re.MULTILINE)
_VALUE_MAX = 2000
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_JSON_LITERALS = frozenset({"null", "true", "false"})


def _field_name(key: str) -> str:
    return re.sub(r"[ .-]", "_", _CAMEL.sub("_", key.strip())).lower()


def _quoted(text: str, pos: int, limit: int) -> tuple[Span | None, int]:
    """The inside of the string literal opening at ``pos`` (one line, escapes skipped), or None; and where
    the scan stopped."""
    q, i = text[pos], pos + 1
    while i < limit and text[i] != "\n":
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == q:
            return (pos + 1, i), i + 1
        i += 1
    return None, i


def _field_values(text: str, pos: int, json: bool) -> tuple[list[Span], int]:
    """The value that starts at ``pos`` and where reading it stopped: a string (its inside), a list of
    strings (each one; an unquoted YAML flow list as a whole), or a scalar. An object, or a list of
    objects, is left to its own keys (the scan stops at its first bracket)."""
    limit = min(len(text), pos + _VALUE_MAX)
    if pos >= limit:
        return [], pos
    c = text[pos]
    if c in "\"'":
        span, stop = _quoted(text, pos, limit)
        return ([span] if span else []), stop
    if c == "[":
        spans: list[Span] = []
        i, quoted = pos + 1, False
        while i < limit:
            ch = text[i]
            if ch in "[{":
                return [], pos + 1  # a structure: its own keys are read
            if ch == "]":
                if not quoted and text[pos + 1 : i].strip():
                    spans.append(_trim(text, pos + 1, i))  # [Jane, Doe] (YAML)
                return spans, i + 1
            if ch in "\"'":
                span, i = _quoted(text, i, limit)
                if span is None:
                    return spans, i
                spans.append(span)
                quoted = True
                continue
            i += 1
        return spans, i
    if c in "{\n\r":
        return [], pos
    ends = ",}]\r\n" if json else "\r\n"
    i = pos
    while i < limit and text[i] not in ends and not (not json and text.startswith(" #", i)):
        i += 1
    span = _trim(text, pos, i)
    value = text[span[0] : span[1]]
    if not value or value.lower() in _JSON_LITERALS or value in ("|", ">", "~"):
        return [], i
    return [span], i


def _fields(text: str, header_glob: re.Pattern[str]) -> Iterator[Span]:
    for rx, json in ((_JSON_KEY, True), (_LINE_KEY, False)):
        pos = 0
        while (m := rx.search(text, pos)) is not None:
            pos = m.end()
            if not header_glob.match(_field_name(m.group(1))):
                continue
            spans, pos = _field_values(text, m.end(), json)  # (next key after what was read: linear)
            pos = max(pos, m.end())
            for a, b in spans:
                if b > a and not text.startswith("[redacted:", a):
                    yield a, b


def columns(names: Iterable[str]) -> Kind:
    """A kind that redacts the cells of the columns whose header matches one of ``names`` (lowercase
    globs; spaces, dots and dashes in a header count as underscores), and the values of JSON, YAML and
    key=value fields named the same way (see _fields). Linear: a line is split once per separator it is
    tried with, every header cell is matched against all the globs in one regex, and a field's value is
    looked for within a fixed distance of its key."""
    lowered = [n.lower() for n in names]
    header_glob = re.compile("|".join(f"(?:{fnmatch.translate(n)})" for n in lowered)) if lowered else None
    hint = _literal_hint(lowered)

    def header(text: str, start: int, end: int) -> tuple[str, bool, int, list[int]] | None:
        if header_glob is None:
            return None
        markdown = text.startswith("|", start)
        for sep in ("|",) if markdown else _SEPARATORS:
            if not markdown and text.find(sep, start, end) == -1:
                continue
            cells = _row(text, start, end, sep, markdown)
            if cells is None or len(cells) < 2:
                continue
            hits = [
                j
                for j, span in enumerate(cells)
                if span[1] - span[0] <= _HEADER_CELL_MAX and header_glob.match(_header_name(text, span))
            ]
            if hits:
                return sep, markdown, len(cells), hits
        return None

    def find(text: str) -> Iterator[Span]:
        if header_glob is None or (hint is not None and hint.search(text) is None):
            return
        yield from _spans_sorted(text)

    def _spans_sorted(text: str) -> Iterator[Span]:
        # Redactor.text replaces spans in order and skips one that starts inside an earlier one.
        assert header_glob is not None
        yield from sorted({*_table_spans(text), *_fields(text, header_glob)})

    def _table_spans(text: str) -> Iterator[Span]:
        table: tuple[str, bool, int, list[int]] | None = None
        numbered = False  # the table came from read_file: its rows carry a line-number prefix too
        pos, n = 0, len(text)
        while pos < n:
            nl = text.find("\n", pos)
            end = n if nl == -1 else nl
            line_end = end - 1 if end > pos and text[end - 1] == "\r" else end
            prefix = _LINE_NO.match(text, pos, line_end)
            if table is not None:
                sep, markdown, width, hits = table
                start = prefix.end() if numbered and prefix else pos
                if markdown and _MD_SEPARATOR.match(text, start, line_end):
                    pos = end + 1
                    continue
                if numbered and prefix is None:  # read_file numbers every line: this one isn't its output
                    cells = None
                elif (
                    regular := _regular_cells(text, start, line_end, sep, markdown, width, hits)
                ) is not None:
                    for a, b in regular:
                        if b > a and not text.startswith("[redacted:", a):
                            yield a, b
                    pos = end + 1
                    continue
                else:
                    cells = _row(text, start, line_end, sep, markdown)
                if cells is not None and len(cells) >= 2:
                    # A ragged row (an unquoted separator in a value, a missing cell) stays in the table
                    # and fails closed: every cell its column could have shifted into is redacted.
                    shift = len(cells) - width
                    targets = sorted(
                        {
                            k
                            for j in hits
                            for k in range(max(0, j + min(0, shift)), min(len(cells), j + max(0, shift) + 1))
                        }
                    )
                    for k in targets:
                        a, b = cells[k]
                        if b > a and not text.startswith("[redacted:", a):
                            yield a, b
                    pos = end + 1
                    continue
            # A header: as numbered by read_file, else the line as it is (a raw TSV may start with digits).
            if hint is not None and hint.search(text, pos, line_end) is None:
                table = None
            else:
                table = header(text, prefix.end(), line_end) if prefix else None
                numbered = table is not None
                if table is None:
                    table = header(text, pos, line_end)
            pos = end + 1

    return Kind(find)


# ---------------------------------------------------------------------------- personal data in free text
#
# For clinical notes and letters (the healthcare pack), after the HHS Safe Harbor list: names next to a
# label or a title ("Patient: Jane Doe", "Mr. Smith"), every date (the year included: a year alone is
# rarely an identifier, but "2026-11-02" next to a diagnosis is), street addresses and PO boxes, ZIP codes
# and postcodes, ages over 89. Patterns can't find a name that nothing marks as one ("Jane was admitted"),
# which is why such a pack also keeps the text on this machine (bosun.residency).


def _patterns(*patterns: str) -> Kind:
    """A kind from several patterns (each may have its own group v), found in text order."""
    kinds = [_regex(p) for p in patterns]

    def find(text: str) -> Iterator[Span]:
        return iter(sorted(s for k in kinds for s in k.find(text)))

    return Kind(find)


_UP, _LETTER = "A-ZÀ-ÖØ-Þ", "A-Za-zÀ-ÖØ-öø-ÿ"
# A whole word (no backtracking into a shorter one) that isn't a label: "Jane Doe, MRN: A123" names Jane Doe
# and leaves "MRN:" for the record-number pattern.
_WORD = rf"[{_UP}][{_LETTER}'’\-]{{1,30}}(?![{_LETTER}'’\-])(?![ \t]{{0,3}}[:#=])"
_NAME = rf"{_WORD}(?:,?[ \t]{{1,2}}(?:{_WORD}|[{_UP}]\.)){{0,3}}"
# Words that start a sentence after "Patient:" rather than a name.
_NOT_A_NAME = (
    r"(?!(?:Is|Has|Was|Had|Presents|Presented|Reports|Reported|Denies|Complains|States|Admitted|Seen|Here|"
    r"Alert|Awake|Male|Female|Unknown|None|Not|No|The|A|An|With|In|On)\b)"
)
_PERSON_LABEL = (
    r"(?i:\b(?:patient(?:'s)?(?:[ \t]name)?|pt(?:[ \t]name)?|name|(?:full|first|last|given|family|maiden)"
    r"[ \t]name|surname|mother|father|parent|spouse|partner|husband|wife|son|daughter|brother|sister|guardian|"
    r"caregiver|next[ \t]of[ \t]kin|nok|emergency[ \t]contact|contact|informant|(?:referring|attending|"
    r"primary)?[ \t]?(?:physician|doctor|provider|clinician|nurse|gp|surgeon)))[ \t]{0,3}[:\-–][ \t]{0,3}"
)
_MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_STREET = (
    r"(?:Street|St|Road|Rd|Avenue|Ave|Lane|Ln|Drive|Dr|Boulevard|Blvd|Court|Ct|Way|Place|Pl|Terrace|Ter|Close|"
    r"Crescent|Cres|Highway|Hwy|Parkway|Pkwy|Square|Sq|Circle|Cir|Trail|Trl|Grove|Gardens|Row|Mews|Walk)"
)
_STATES = (
    r"(?:AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|"
    r"NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|PR)"
)
_AGE = r"(?P<v>9\d|1[0-2]\d)"  # 90 to 129: Safe Harbor groups every age over 89

_FREE_TEXT: dict[str, Kind] = {
    "name": _patterns(
        rf"{_PERSON_LABEL}{_NOT_A_NAME}(?P<v>{_NAME})",
        rf"(?i:\b(?:seen|signed|dictated|referred|reviewed|examined|discharged)[ \t]by)[ \t]{{1,3}}"
        rf"(?:Dr\.?[ \t]{{1,2}})?{_NOT_A_NAME}(?P<v>{_NAME})",
        rf"(?<![A-Za-z])(?:Mr|Mrs|Ms|Miss|Mx|Dr|Prof)\.?[ \t]{{1,2}}(?P<v>{_NAME})",
    ),
    "date": _patterns(
        r"(?<![\d-])\d{4}-\d{1,2}-\d{1,2}(?![\d-])",
        r"(?<![\d/-])\d{1,2}[/-]\d{1,2}[/-](?:\d{4}|\d{2})(?![\d/-])",
        r"(?<![\d.])\d{1,2}\.\d{1,2}\.\d{4}(?!\d|\.\d)",  # a full stop may end the sentence
        rf"(?<![A-Za-z]){_MONTH}\.?[ \t]{{1,2}}(?:\d{{1,2}}(?:st|nd|rd|th)?(?:,?[ \t]{{1,2}}\d{{4}})?|\d{{4}})(?!\d)",
        rf"(?<![\d.])\d{{1,2}}(?:st|nd|rd|th)?[ \t]{{1,2}}(?:of[ \t]{{1,2}})?{_MONTH}(?![A-Za-z])\.?(?:,?[ \t]{{1,2}}\d{{4}}(?!\d))?",
    ),
    "address": _patterns(
        rf"(?<![\w-])\d{{1,5}}[A-Za-z]?(?:-\d{{1,5}})?(?:[ \t]{{1,2}}[A-Z][A-Za-z'’.\-]{{0,30}}){{1,4}}[ \t]{{1,2}}"
        rf"{_STREET}(?![A-Za-z])\.?(?:,?[ \t]{{1,2}}(?:Apt|Apartment|Flat|Unit|Suite|Ste|#)\.?[ \t]{{0,2}}[A-Z0-9-]{{1,6}})?",
        r"(?i:\bP\.?[ \t]?O\.?[ \t]?Box[ \t]{1,2}\d{1,6}\b)",
    ),
    "zip": _patterns(
        r"(?i:\b(?:zip(?:[ \t]?code)?|postcode|postal[ \t]code))[ \t]{0,3}[:#]?[ \t]{0,3}"
        r"(?P<v>\d{5}(?:-\d{4})?|[A-Za-z]{1,2}\d[A-Za-z\d]?[ \t]?\d[A-Za-z]{2})(?![\w])",
        rf"(?<![A-Za-z]){_STATES}[ \t]{{1,2}}(?P<v>\d{{5}}(?:-\d{{4}})?)(?![\d-])",
        r"(?<![A-Za-z0-9])[A-Z]{1,2}\d[A-Z\d]? \d[A-Z]{2}(?![A-Za-z0-9])",  # UK
    ),
    "age": _patterns(
        rf"(?<![\d.]){_AGE}[ \t-]{{0,2}}(?i:-?y(?:ea)?rs?[ \t-]old|y/?o)(?![A-Za-z])",
        rf"(?i:\bage(?:d|[ \t]{{0,2}}:)?)[ \t]{{0,3}}{_AGE}(?!\d|\.\d)",
    ),
}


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
        r"|\bglpat-[A-Za-z0-9_-]{20,}\b"  # GitLab
        r"|\bnpm_[A-Za-z0-9]{36}\b"  # npm
        r"|\bhf_[A-Za-z0-9]{30,}\b"  # Hugging Face
        r"|\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"  # SendGrid
        r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
        # the password in scheme://user:password@host
        r"|(?i:\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@]{0,64}:(?P<v>[^\s/@]{1,128})@)"
        # Authorization: Bearer <token>, and --password <value> on a command line
        r"|(?i:(?<=bearer )[A-Za-z0-9._~+/=-]{12,})"
        r"|(?i:(?<=--password )|(?<=--passwd )|(?<=--token )|(?<=--secret ))[^\s\"'-][^\s\"']{3,}"
    ),
    # "password=...", "token: ..." and the like: the value only, the key stays readable.
    "assignments": Kind(_assignments),
    **_FREE_TEXT,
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
        table_columns: Iterable[tuple[str, Iterable[str]]] = (),
    ) -> None:
        """``table_columns``: (kind, header names) pairs, see :func:`columns`. They run first, so a value
        pattern never splits a cell before its column is recognized."""
        self.rules: list[tuple[str, Kind]] = [(name, columns(heads)) for name, heads in table_columns]
        self.rules += [(k, KINDS[k]) for k in dict.fromkeys(kinds) if k in KINDS]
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
