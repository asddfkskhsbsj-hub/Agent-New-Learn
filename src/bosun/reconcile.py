"""Two-source reconciliation: the deterministic engine behind the ``reconcile`` tool. Pure: no I/O.

Money is integer minor units (cents), parsed exactly from text. A value is rejected with the reason, never
rounded or guessed, when it has more decimals than its currency has (ISO 4217 minor units: JPY 0, USD 2,
KWD 3; ``Format.places``) or separators that could be read two ways
("1,234" when the decimal separator is a comma). Rows are matched by explicit rules, applied in this order,
and each row is used at most once:

1. ``reference+amount``: same reference, amount and currency. Equal groups are paired in date order.
2. ``reversal``: on one side, an entry and its exact negative with the same reference (posted, then reversed).
3. ``split``: the rows of one reference sum to the same amount on both sides (one payment for several
   lines, or several payments for one).
4. ``amount+date``: same amount and currency, dates at most ``date_window_days`` apart, and each row the
   other's only candidate. Rows whose reference appears on both sides are left to rules 1-3 and review.
5. ``combination``: one row equals the sum of 2 to 4 rows on the other side within the date window, and no
   other set of those rows does.

Before the rules, the decisions a person recorded for these files (rule ``manual``, see ``Decision``) are
applied, each checked again as when it was made. Rule 4 runs again after rule 5, because a combination can
leave a pair unique. A row with more than one
candidate is never matched by guessing: it stays unmatched and goes to review as ``ambiguous``. Near misses
go to review too: ``partial`` (one reference, different totals), ``duplicate`` and ``currency_mismatch``.
Every row ends in exactly one place, so the tie-out is an identity the report states per currency:
left total - right total = unmatched left - unmatched right.
"""

from __future__ import annotations

import bisect
import datetime as dt
import hashlib
import hmac
import itertools
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

SCHEMA = "bosun.reconciliation/1"
# Reports saved before the project was renamed from rein carry this id; they are read as they are.
SCHEMAS = (SCHEMA, "rein.reconciliation/1")
Side = Literal["left", "right"]
SIDES: tuple[Side, Side] = ("left", "right")
ReviewKind = Literal["ambiguous", "partial", "duplicate", "currency_mismatch"]
Status = Literal["incomplete", "no_activity", "differences", "reconciled"]


def status_of(*, rejected: bool, in_scope: int, unmatched: int) -> Status:
    """``incomplete``: rows weren't read. ``no_activity``: neither file has a row in scope, so nothing was
    compared: an empty export or a period that leaves nothing looks just like a month without activity, and is
    never "reconciled". ``differences``: rows are left unmatched. ``reconciled``: every row in scope matched."""
    if rejected:
        return "incomplete"
    if not in_scope:
        return "no_activity"
    return "differences" if unmatched else "reconciled"


COMBINATION_MAX_PARTS = 4
COMBINATION_MAX_CANDIDATES = 12  # rows in the window; C(12, 2..4) = 781 sums at most per row
COMBINATION_MAX_ROWS = 2000  # unmatched rows per currency above which rule 5 is skipped (with a note)

# Header names recognized when a column isn't named (compared after _header_key).
AUTO_COLUMNS: dict[str, tuple[str, ...]] = {
    "date": ("date", "posted", "posting_date", "booking_date", "value_date", "transaction_date", "txn_date"),
    "amount": ("amount", "value", "net", "net_amount", "total", "amt"),
    "debit": ("debit", "dr", "withdrawal", "paid_out", "money_out"),
    "credit": ("credit", "cr", "deposit", "paid_in", "money_in"),
    "reference": ("reference", "ref", "invoice", "invoice_number", "invoice_no", "document", "doc_no"),
    "currency": ("currency", "ccy", "cur"),
    "description": ("description", "memo", "narrative", "details", "payee", "text"),
}
_CHARGE = re.compile(r"\b(?:fees?|charges?|commission|interest)\b", re.IGNORECASE)


# ISO 4217 minor units that aren't 2 (every other currency code has 2). A file can hold several currencies,
# so each amount is read, stored and shown in its own currency's minor units.
ISO_MINOR_UNITS: dict[str, int] = {
    **dict.fromkeys(
        (
            *("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI", "VND"),
            *("VUV", "XAF", "XOF", "XPF"),
        ),
        0,
    ),
    **dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3),
    **dict.fromkeys(("CLF", "UYW"), 4),
}
Places = Callable[[str], int]  # currency -> its decimal places


class ReconcileError(ValueError):
    """The inputs can't be reconciled at all (no amount column, an unknown column name, ...)."""


# ---------------------------------------------------------------------------- parsing


@dataclass(frozen=True, slots=True)
class Columns:
    """Which header holds what. Unnamed fields are recognized from AUTO_COLUMNS."""

    amount: str | None = None
    debit: str | None = None
    credit: str | None = None
    date: str | None = None
    reference: str | None = None
    currency: str | None = None
    description: str | None = None


@dataclass(frozen=True, slots=True)
class Format:
    decimals: int = 2  # for rows without a currency (a currency's own places come from ISO 4217)
    currency_decimals: Mapping[str, int] = field(default_factory=dict)  # your overrides, by currency code
    decimal_separator: Literal[".", ","] = "."
    date_format: str | None = None  # strptime format; default ISO 8601 (YYYY-MM-DD, a time part ignored)
    default_currency: str = ""  # for a file without a currency column
    negate: bool = False  # flip this side's signs (a ledger's view of a bank account is the bank's negated)

    def places(self, currency: str) -> int:
        """Decimal places of ``currency``: yours, else ISO 4217's (2 unless listed), and ``decimals`` for
        rows without a currency."""
        c = currency.upper()
        if c in self.currency_decimals:
            return self.currency_decimals[c]
        return ISO_MINOR_UNITS.get(c, 2) if c else self.decimals


@dataclass(frozen=True, slots=True, eq=False)  # identity equality: (side, row) is unique anyway
class Entry:
    side: Side
    row: int  # line number in its file, the header being line 1
    date: dt.date | None
    reference: str
    key: str  # the reference as compared: upper case, without spaces, dashes, dots, slashes, underscores
    amount: int  # minor units, signed
    currency: str
    description: str


@dataclass(frozen=True, slots=True)
class Rejected:
    side: Side
    row: int
    reason: str


def _header_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def resolve_columns(header: Sequence[str], given: Columns | None = None) -> dict[str, int]:
    """Field -> column index. A named column must exist; the others are recognized by name."""
    given = given or Columns()
    keys = [_header_key(h) for h in header]
    named = {f: getattr(given, f) for f in Columns.__dataclass_fields__ if getattr(given, f) is not None}
    if "amount" in named and named.keys() & {"debit", "credit"}:
        raise ReconcileError("name an amount column or debit/credit columns, not both")
    out: dict[str, int] = {}
    for fname, name in named.items():
        if _header_key(name) not in keys:
            raise ReconcileError(f"no column {name!r} (columns: {', '.join(header)})")
        out[fname] = keys.index(_header_key(name))
    for fname, names in AUTO_COLUMNS.items():
        if fname in named:
            continue
        hit = next((keys.index(n) for n in names if n in keys), None)
        if hit is not None and hit not in out.values():
            out[fname] = hit
    if named.keys() & {"debit", "credit"}:
        out.pop("amount", None)
    elif "amount" in out:
        out.pop("debit", None)
        out.pop("credit", None)
    if not out.keys() & {"amount", "debit", "credit"}:
        raise ReconcileError(f"no amount column found (columns: {', '.join(header)}): name it in the columns")
    return out


_DIGITS = re.compile(r"\d+(?:\.\d+)?")


def parse_amount(text: str, fmt: Format, currency: str = "") -> int:
    """``text`` in ``currency``'s minor units, or ValueError saying why it isn't an exact amount."""
    places = fmt.places(currency)
    shown = text.strip()
    s = shown.replace(" ", "").replace(" ", "")
    for symbol in "$€£¥":
        s = s.replace(symbol, "")
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1]
    if s.endswith("-") and not negative:
        negative, s = True, s[:-1]
    if s[:1] in ("+", "-") and not negative:
        negative, s = s[0] == "-", s[1:]
    thousands = "," if fmt.decimal_separator == "." else "."
    if thousands in s:
        whole = s.split(fmt.decimal_separator, 1)[0]
        if not re.fullmatch(r"\d{1,3}(?:" + re.escape(thousands) + r"\d{3})+", whole):
            raise ValueError(f"{shown!r} could be read two ways: set decimal_separator")
        s = s.replace(thousands, "")
    s = s.replace(fmt.decimal_separator, ".")
    if not _DIGITS.fullmatch(s):
        raise ValueError(f"{shown!r} is not an amount" if shown else "no amount")
    if "." in s and len(s.split(".", 1)[1]) > places:
        unit = f" ({currency.upper()})" if currency else ""
        raise ValueError(f"{shown!r} has more than {places} decimal places{unit}")
    minor = int(Decimal(s).scaleb(places))
    return -minor if negative else minor


_ISO = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[T ][0-9:.+\-Z]*)?")


def parse_date(text: str, fmt: Format) -> dt.date:
    s = text.strip()
    if not s:
        raise ValueError("no date")
    if fmt.date_format:
        try:
            return dt.datetime.strptime(s, fmt.date_format).date()
        except ValueError as e:
            raise ValueError(f"{s!r} does not match date_format {fmt.date_format!r}") from e
    m = _ISO.fullmatch(s)
    if m is None:
        raise ValueError(f"{s!r} is not an ISO date (YYYY-MM-DD): set date_format, e.g. %d/%m/%Y")
    try:
        return dt.date.fromisoformat(m.group(1))
    except ValueError as e:
        raise ValueError(f"{s!r} is not a valid date") from e


def reference_key(reference: str) -> str:
    return re.sub(r"[\s\-_./]+", "", reference.upper())


def parse_rows(
    side: Side, rows: Iterable[tuple[int, Sequence[str]]], cols: dict[str, int], fmt: Format
) -> tuple[list[Entry], list[Rejected]]:
    """``rows``: (line number, cells) for each line after the header. Blank lines are skipped."""
    entries: list[Entry] = []
    rejected: list[Rejected] = []

    def cell(cells: Sequence[str], fname: str) -> str:
        i = cols.get(fname)
        return cells[i].strip() if i is not None and i < len(cells) else ""

    for line, cells in rows:
        if not any(c.strip() for c in cells):
            continue
        currency = (cell(cells, "currency") or fmt.default_currency).upper()
        try:
            if "amount" in cols:
                amount = parse_amount(cell(cells, "amount"), fmt, currency)
            else:
                debit, credit = cell(cells, "debit"), cell(cells, "credit")
                if not debit and not credit:
                    raise ValueError("no debit or credit")
                amount = (parse_amount(credit, fmt, currency) if credit else 0) - (
                    parse_amount(debit, fmt, currency) if debit else 0
                )
            date = parse_date(cell(cells, "date"), fmt) if "date" in cols else None
        except ValueError as e:
            rejected.append(Rejected(side, line, str(e)))
            continue
        reference = cell(cells, "reference")
        entries.append(
            Entry(
                side=side,
                row=line,
                date=date,
                reference=reference,
                key=reference_key(reference),
                amount=-amount if fmt.negate else amount,
                currency=currency,
                description=cell(cells, "description"),
            )
        )
    return entries, rejected


def split_period(
    entries: list[Entry], start: dt.date | None, end: dt.date | None
) -> tuple[list[Entry], list[Entry]]:
    """(inside, outside) the period, both ends included. Undated entries are inside."""

    def inside(e: Entry) -> bool:
        return e.date is None or ((start is None or e.date >= start) and (end is None or e.date <= end))

    return [e for e in entries if inside(e)], [e for e in entries if not inside(e)]


# ---------------------------------------------------------------------------- matching


@dataclass(frozen=True, slots=True)
class Decision:
    """A match a person made of rows the rules left open (rule ``manual``): which rows (by ``row_keys``), why,
    and when. Recorded once, applied again to every later run of the same files while those rows are there."""

    id: str
    left: tuple[str, ...]
    right: tuple[str, ...]
    note: str
    decided_at: str  # ISO 8601


@dataclass(slots=True)
class Match:
    rule: str
    left: list[Entry]
    right: list[Entry]
    decision: Decision | None = None


@dataclass(slots=True)
class Review:
    kind: ReviewKind
    left: list[Entry]
    right: list[Entry]
    detail: str


@dataclass(slots=True)
class Result:
    matches: list[Match] = field(default_factory=list)
    unmatched: list[Entry] = field(default_factory=list)
    review: list[Review] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def row_keys(entries: Iterable[Entry], secret: bytes) -> dict[Entry, str]:
    """A stable identity for each row that doesn't depend on its line number: a keyed hash of its side and
    what it says, and its position among identical rows (so a duplicate payment keeps a key of its own). Keyed
    with ``secret``, because a row can hold a card number, and a plain hash of it could be checked against
    guesses."""
    seen: dict[str, int] = defaultdict(int)
    out: dict[Entry, str] = {}
    for e in sorted(entries, key=lambda e: (e.side, e.row)):
        what = "\x1f".join(
            (
                e.side,
                e.date.isoformat() if e.date else "",
                e.reference,
                str(e.amount),
                e.currency,
                e.description,
            )
        )
        n = seen[what]
        seen[what] += 1
        out[e] = hmac.new(secret, f"{what}\x1e{n}".encode(), hashlib.sha256).hexdigest()[:24]
    return out


def decision_problem(left: Sequence[tuple[str, Decimal]], right: Sequence[tuple[str, Decimal]]) -> str | None:
    """Why rows (currency, amount) on each side can't be matched by hand, or None: one side is empty, they
    are in more than one currency, or their sums differ (the difference is stated)."""
    if not left or not right:
        return "choose at least one row on each side"
    currencies = {c for c, _ in (*left, *right)}
    if len(currencies) > 1:
        return f"the rows are in {', '.join(sorted(c or '(no currency)' for c in currencies))}: one currency only"
    delta = sum((a for _, a in left), Decimal(0)) - sum((a for _, a in right), Decimal(0))
    if delta:
        return f"the sums differ by {delta}: a match has to balance"
    return None


def _days_between(a: Entry, b: Entry) -> int | None:
    return abs((a.date - b.date).days) if a.date is not None and b.date is not None else None


def _order(e: Entry) -> tuple[dt.date, int]:
    return (e.date or dt.date.min, e.row)


def _other(side: Side) -> Side:
    return "right" if side == "left" else "left"


def format_minor(amount: int, decimals: int = 2) -> str:
    sign = "-" if amount < 0 else ""
    whole, frac = divmod(abs(amount), 10**decimals)
    return f"{sign}{whole}.{frac:0{decimals}d}" if decimals else f"{sign}{whole}"


class _Matcher:
    """One run. ``free`` holds the unmatched rows of each side in date order (dicts used as ordered sets)."""

    def __init__(
        self,
        entries: list[Entry],
        window: int,
        places: Places,
        decisions: Sequence[Decision] = (),
        keys: dict[Entry, str] | None = None,
    ) -> None:
        self.window = window
        self.places = places
        self.decisions = decisions
        self.keys = keys or {}
        self.free: dict[Side, dict[Entry, None]] = {
            s: dict.fromkeys(sorted((e for e in entries if e.side == s), key=_order)) for s in SIDES
        }
        # (currency, amount) -> that side's dated rows in date order and their ordinal days, for bisecting.
        self.by_amount: dict[Side, dict[tuple[str, int], tuple[list[Entry], list[int]]]] = {}
        for s in SIDES:
            groups: dict[tuple[str, int], tuple[list[Entry], list[int]]] = defaultdict(lambda: ([], []))
            for e in self.free[s]:
                if e.date is not None:
                    rows, days = groups[(e.currency, e.amount)]
                    rows.append(e)
                    days.append(e.date.toordinal())
            self.by_amount[s] = dict(groups)
        # References found on both sides: their rows are settled by the reference rules (1-3) or go to review,
        # never paired with another reference's row by amount alone (rules 4 and 5).
        refs = {s: {e.key for e in self.free[s] if e.key} for s in SIDES}
        self.linked = refs["left"] & refs["right"]
        self.result = Result()
        self.combination_reviews: list[Review] = []

    def _take(
        self, rule: str, left: list[Entry], right: list[Entry], decision: Decision | None = None
    ) -> None:
        for e in left + right:
            del self.free[e.side][e]
        self.result.matches.append(Match(rule, sorted(left, key=_order), sorted(right, key=_order), decision))

    def manual(self) -> None:
        """The recorded decisions, each checked again; one that no longer fits is noted, never forced."""
        by_key = {k: e for e, k in self.keys.items()}
        for d in self.decisions:
            rows = {s: [by_key.get(k) for k in (d.left if s == "left" else d.right)] for s in SIDES}
            found = {s: [e for e in rows[s] if e is not None and e.side == s] for s in SIDES}
            if any(len(found[s]) != len(rows[s]) for s in SIDES):
                problem: str | None = "its rows are not in the files as they were when it was made"
            elif any(e not in self.free[e.side] for s in SIDES for e in found[s]):
                problem = "one of its rows is matched by another decision"
            else:
                problem = decision_problem(
                    *(
                        [(e.currency, Decimal(e.amount).scaleb(-self.places(e.currency))) for e in found[s]]
                        for s in SIDES
                    )
                )
            if problem is None:
                self._take("manual", found["left"], found["right"], d)
            else:
                self.result.notes.append(f"decision {d.id} ({d.note[:60]}) not applied: {problem}")

    def _candidates(self, e: Entry, limit: int | None = None) -> list[Entry]:
        """Free rows on the other side with e's amount and currency, dated within the window."""
        if e.date is None or e.key in self.linked:
            return []
        other = _other(e.side)
        rows, days = self.by_amount[other].get((e.currency, e.amount), ([], []))
        day = e.date.toordinal()
        out = []
        free = self.free[other]
        for i in range(
            bisect.bisect_left(days, day - self.window), bisect.bisect_right(days, day + self.window)
        ):
            o = rows[i]
            if o in free and o.key not in self.linked:
                out.append(o)
                if limit is not None and len(out) >= limit:
                    break
        return out

    def _by_key(self, *, with_amount: bool) -> dict[tuple[Any, ...], dict[Side, list[Entry]]]:
        """Free rows with a reference, by (currency, key[, amount]), each side in date order."""
        groups: dict[tuple[Any, ...], dict[Side, list[Entry]]] = defaultdict(
            lambda: {"left": [], "right": []}
        )
        for s in SIDES:
            for e in self.free[s]:
                if e.key:
                    groups[(e.currency, e.key, e.amount) if with_amount else (e.currency, e.key)][s].append(e)
        return groups

    # The rules, in the order run() applies them.

    def by_reference_and_amount(self) -> None:
        """A reference and amount found once on each side are one transaction. Found more often (a duplicate
        payment, a reference reused month after month, two references that normalize alike), they say nothing
        about which row is which: only rows that are each other's one counterpart within the date window are
        paired, and the rest goes to review (reviews), never paired by their order in the file."""
        for g in self._by_key(with_amount=True).values():
            lt, rt = g["left"], g["right"]
            if len(lt) == 1 and len(rt) == 1:
                self._take("reference+amount", lt, rt)
                continue
            near = lambda e, others: [  # noqa: E731
                o
                for o in others
                if e.date is not None and o.date is not None and abs((e.date - o.date).days) <= self.window
            ]
            pairs = [(a, c[0]) for a in lt if len(c := near(a, rt)) == 1 and len(near(c[0], lt)) == 1]
            for a, b in pairs:  # each is the other's only counterpart, so the pairs are disjoint
                self._take("reference+amount", [a], [b])

    def reversals(self) -> None:
        """An entry and its negative under one reference, on one side, dated within the window: a posting and
        its reversal. Nothing else is taken, because the reference and amount alone don't make two rows one
        transaction: several rows of either sign (which reverses which?), a pair further apart than the window
        (a reversal, or a refund and a new charge?) or an undated one stay free. A split can still settle the
        reference against the other side, and reviews() lists what stays."""
        for s in SIDES:
            for rows in self._reversible(s).values():
                if len(rows) == 2 and (days := _days_between(*rows)) is not None and days <= self.window:
                    self._take("reversal", rows if s == "left" else [], rows if s == "right" else [])

    def _reversible(self, side: Side) -> dict[tuple[str, str, int], list[Entry]]:
        """Free rows of ``side`` by (currency, key, size of the amount), date order, where both signs occur."""
        groups: dict[tuple[str, str, int], list[Entry]] = defaultdict(list)
        for e in self.free[side]:
            if e.key and e.amount:
                groups[(e.currency, e.key, abs(e.amount))].append(e)
        return {k: rows for k, rows in groups.items() if len({e.amount > 0 for e in rows}) == 2}

    def splits(self) -> None:
        """One row on one side equal to all of its reference's rows on the other (an invoice paid in parts, a
        payment of several lines). Many rows on both sides with equal totals prove only that the sums agree,
        not which rows belong together, so they go to review."""
        for g in self._by_key(with_amount=False).values():
            lt, rt = g["left"], g["right"]
            if len({e.amount for e in lt + rt}) == 1:
                continue  # rows of one amount are no split: that is rule 1's group, which it left for review
            one_to_many = (len(lt) == 1 and len(rt) > 1) or (len(rt) == 1 and len(lt) > 1)
            if one_to_many and sum(e.amount for e in lt) == sum(e.amount for e in rt):
                self._take("split", lt, rt)

    def by_amount_and_date(self) -> None:
        pairs = []
        for e in self.free["left"]:
            cands = self._candidates(e, limit=2)
            if len(cands) == 1 and len(self._candidates(cands[0], limit=2)) == 1:
                pairs.append((e, cands[0]))
        for a, b in pairs:  # each is the other's only candidate, so the pairs are disjoint
            self._take("amount+date", [a], [b])

    def combinations(self) -> None:
        crowded = 0
        for currency in sorted({e.currency for s in SIDES for e in self.free[s]}):
            count = sum(e.currency == currency for s in SIDES for e in self.free[s])
            if count > COMBINATION_MAX_ROWS:
                self.result.notes.append(
                    f"{currency or 'no currency'}: combination matching skipped "
                    f"({count} unmatched rows, limit {COMBINATION_MAX_ROWS})"
                )
                continue
            for s in SIDES:
                other = _other(s)
                pool = [
                    o
                    for o in self.free[other]
                    if o.currency == currency and o.date is not None and o.key not in self.linked
                ]
                days = [o.date.toordinal() for o in pool if o.date is not None]
                for e in [
                    e
                    for e in self.free[s]
                    if e.currency == currency and e.amount and e.key not in self.linked
                ]:
                    if e not in self.free[s] or e.date is None:
                        continue
                    day = e.date.toordinal()
                    lo, hi = (
                        bisect.bisect_left(days, day - self.window),
                        bisect.bisect_right(days, day + self.window),
                    )
                    cands = [
                        o
                        for o in pool[lo:hi]
                        if o in self.free[other]
                        and (o.amount > 0) == (e.amount > 0)
                        and abs(o.amount) < abs(e.amount)
                    ]
                    if len(cands) < 2:
                        continue
                    if len(cands) > COMBINATION_MAX_CANDIDATES:
                        crowded += 1  # too many to be sure only one set adds up, and bosun never guesses
                        continue
                    found = [
                        list(combo)
                        for k in range(2, min(COMBINATION_MAX_PARTS, len(cands)) + 1)
                        for combo in itertools.combinations(cands, k)
                        if sum(o.amount for o in combo) == e.amount
                    ]
                    if len(found) == 1:
                        self._take(
                            "combination", [e] if s == "left" else found[0], found[0] if s == "left" else [e]
                        )
                    elif found:
                        parts = sorted({o for f in found for o in f}, key=_order)
                        sets = "; ".join("+".join(str(o.row) for o in f) for f in found[:5])
                        self.combination_reviews.append(
                            Review(
                                "ambiguous",
                                [e] if s == "left" else parts,
                                parts if s == "left" else [e],
                                f"{len(found)} sets of {other} rows add up to {s} row {e.row} (rows {sets})",
                            )
                        )
        if crowded:
            self.result.notes.append(
                f"combination matching skipped {crowded} rows with more than {COMBINATION_MAX_CANDIDATES} "
                "candidates in the date window"
            )

    def reviews(self) -> None:
        """Explain what stays unmatched. A review names unmatched rows only, and a row is in one review at most."""
        listed: set[Entry] = set()

        def add(kind: ReviewKind, rows: list[Entry], detail: str) -> None:
            rows = [e for e in rows if e not in listed]
            if rows:
                listed.update(rows)
                left = sorted((e for e in rows if e.side == "left"), key=_order)
                right = sorted((e for e in rows if e.side == "right"), key=_order)
                self.result.review.append(Review(kind, left, right, detail))

        for r in self.combination_reviews:  # valid only while none of its rows was matched later
            if all(e in self.free[e.side] for e in r.left + r.right):
                add(r.kind, r.left + r.right, r.detail)
        # One reference and amount still on both sides: rule 1 takes every group that is one row on each side when
        # it runs, and groups only shrink after it, so this is a group it could not pair by dates.
        for (currency, _key, amount), same in self._by_key(with_amount=True).items():
            lt, rt = same["left"], same["right"]
            if not (lt and rt):
                continue
            what = f"reference {(lt + rt)[0].reference} {format_minor(amount, self.places(currency))}" + (
                f" {currency}" if currency else ""
            )
            if (
                len(lt) == 1 and len(rt) == 1
            ):  # what dates left of a larger group: never a partial (totals agree)
                detail = f"{what} is also on other rows, so the files don't tell whether these two are one transaction"
            else:
                detail = (
                    f"{what} on {len(lt)} left and {len(rt)} right row{'s' if len(rt) != 1 else ''}: which is which "
                    "can't be told from the files (a duplicate posting or payment?)"
                )
            add("duplicate", lt + rt, detail + ": match them by hand")
        # Same amount within the window but not one to one (rule 4 took every one-to-one pair). Rows chained by
        # dates at most `window` days apart form one group.
        clustered: dict[tuple[str, int], list[Entry]] = defaultdict(list)
        for s in SIDES:
            for e in self.free[s]:
                if self._candidates(e, limit=1):
                    clustered[(e.currency, e.amount)].append(e)
        for (currency, amount), rows in clustered.items():
            rows.sort(key=_order)
            groups: list[list[Entry]] = []
            for e in rows:
                last = groups[-1][-1] if groups else None
                if (
                    last is None
                    or last.date is None
                    or e.date is None
                    or (e.date - last.date).days > self.window
                ):
                    groups.append([e])
                else:
                    groups[-1].append(e)
            for g in groups:
                n_left = sum(e.side == "left" for e in g)
                add(
                    "ambiguous",
                    g,
                    f"{n_left} left and {len(g) - n_left} right rows of {format_minor(amount, self.places(currency))}"
                    + (f" {currency}" if currency else "")
                    + f" dated within {self.window} days of each other: match them by hand",
                )
        matched_once = {
            (e.currency, e.key, e.amount)
            for m in self.result.matches
            if m.rule == "reference+amount"
            for e in m.left
        }
        for (currency, _key), by_side in self._by_key(with_amount=False).items():
            lt, rt = by_side["left"], by_side["right"]
            if lt and rt:
                delta = sum(e.amount for e in lt) - sum(e.amount for e in rt)
                if (
                    delta == 0
                ):  # equal totals over several rows on each side (splits() takes one-to-many only)
                    add(
                        "ambiguous",
                        lt + rt,
                        f"reference {(lt + rt)[0].reference}: {len(lt)} left and {len(rt)} right rows with equal "
                        "totals, but which rows belong together can't be told from the files: match them by hand",
                    )
                    continue
                add(
                    "partial",
                    lt + rt,
                    f"reference {(lt + rt)[0].reference}: left - right = {format_minor(delta, self.places(currency))}"
                    + (f" {currency}" if currency else ""),
                )
            for e in lt + rt:
                if (currency, e.key, e.amount) in matched_once:
                    add(
                        "duplicate",
                        [e],
                        f"reference {e.reference} {format_minor(e.amount, self.places(e.currency))} is already matched once: "
                        "a duplicate posting or payment?",
                    )
        # An amount and its negative under one reference on one side that reversals() didn't take.
        for s in SIDES:
            for (currency, _key, size), rows in self._reversible(s).items():
                pos = sum(e.amount > 0 for e in rows)
                amount = format_minor(size, self.places(currency)) + (f" {currency}" if currency else "")
                days = _days_between(*rows) if len(rows) == 2 else None
                apart = f" dated {days} days apart" if days is not None else ""
                add(
                    "ambiguous",
                    rows,
                    f"reference {rows[0].reference} on the {s}: {pos} row{'s' if pos != 1 else ''} of {amount} "
                    f"and {len(rows) - pos} of -{amount}{apart}: reversals, or separate transactions? That can't "
                    "be told from the file: match them by hand",
                )
        by_key_amount: dict[tuple[str, int], list[Entry]] = defaultdict(list)
        for s in SIDES:
            for e in self.free[s]:
                if e.key:
                    by_key_amount[(e.key, e.amount)].append(e)
        for rows in by_key_amount.values():
            currencies = sorted({e.currency for e in rows})
            if {e.side for e in rows} == {"left", "right"} and len(currencies) > 1:
                add(
                    "currency_mismatch",
                    rows,
                    f"reference {rows[0].reference}: the same amount in {', '.join(c or '(none)' for c in currencies)}",
                )

    def run(self) -> Result:
        self.manual()
        self.by_reference_and_amount()
        self.reversals()
        self.splits()
        self.by_amount_and_date()
        self.combinations()
        self.by_amount_and_date()
        self.reviews()
        self.result.unmatched = [e for s in SIDES for e in self.free[s]]
        return self.result


def match(
    entries: list[Entry],
    *,
    date_window_days: int = 3,
    places: Places | None = None,
    decisions: Sequence[Decision] = (),
    keys: dict[Entry, str] | None = None,
) -> Result:
    """``decisions`` find their rows by ``keys`` (``row_keys`` of ``entries``)."""
    return _Matcher(entries, date_window_days, places or Format().places, decisions, keys).run()


# ---------------------------------------------------------------------------- the report


def _row(e: Entry, places: Places, keys: dict[Entry, str] | None = None) -> dict[str, Any]:
    """A row as evidence: where it is in its file and what it says (and its key, for a decision)."""
    out: dict[str, Any] = {
        "row": e.row,
        "date": e.date.isoformat() if e.date else None,
        "reference": e.reference,
        "amount": format_minor(e.amount, places(e.currency)),
    }
    if e.description:
        out["description"] = e.description
    if keys is not None and e in keys:
        out["key"] = keys[e]
    return out


def _entry(e: Entry, places: Places, keys: dict[Entry, str] | None = None) -> dict[str, Any]:
    """A row on its own (unmatched, excluded): with its side and currency."""
    return {"side": e.side, **_row(e, places, keys), "currency": e.currency}


def _days_apart(m: Match) -> int | None:
    dates = [e.date for e in m.left + m.right if e.date is not None]
    return (max(dates) - min(dates)).days if dates else None


def report(
    sources: dict[Side, dict[str, Any]],
    entries: list[Entry],
    rejected: list[Rejected],
    excluded: list[Entry],
    result: Result,
    *,
    places: Places,
    settings: dict[str, Any],
    keys: dict[Entry, str] | None = None,
) -> dict[str, Any]:
    """The result as JSON-ready data, amounts as exact decimal strings. ``sources``: each side's name and
    file. ``entries``: the rows that took part (those inside the period). ``keys``: each row's key, so a person
    can record a decision about unmatched rows (``apply_decision``)."""
    unmatched = set(result.unmatched)
    totals = []
    for currency in sorted({e.currency for e in entries}):
        sums = dict.fromkeys(itertools.product(SIDES, (False, True)), 0)
        for e in entries:
            if e.currency == currency:
                sums[(e.side, False)] += e.amount
                if e in unmatched:
                    sums[(e.side, True)] += e.amount
        lt, rt, ul, ur = (
            sums[("left", False)],
            sums[("right", False)],
            sums[("left", True)],
            sums[("right", True)],
        )
        totals.append(
            {
                "currency": currency,
                "decimals": places(currency),
                "left": format_minor(lt, places(currency)),
                "right": format_minor(rt, places(currency)),
                "difference": format_minor(lt - rt, places(currency)),
                "unmatched_left": format_minor(ul, places(currency)),
                "unmatched_right": format_minor(ur, places(currency)),
                "balanced": lt - rt == ul - ur,
            }
        )
    by_rule: dict[str, int] = defaultdict(int)
    for m in result.matches:
        by_rule[m.rule] += 1
    items = []
    for e in result.unmatched:
        item = _entry(e, places, keys)
        if _CHARGE.search(f"{e.reference} {e.description}"):
            item["category"] = "charge"
        items.append(item)
    counted = [*entries, *excluded]
    notes = list(result.notes)
    in_scope = {s: sum(e.side == s for e in entries) for s in SIDES}
    outside = {s: sum(e.side == s for e in excluded) for s in SIDES}
    if not entries and not rejected:
        excluded_text = ", ".join(f"{sources[s].get('name', s)} {outside[s]}" for s in SIDES if outside[s])
        notes.append(
            "Neither file has a row in scope"
            + (f" (rows outside the period: {excluded_text})" if excluded_text else "")
            + ": nothing was compared. An empty export or a wrong period looks just like a month without "
            "activity: confirm which it is."
        )
    else:
        opposite: tuple[tuple[Side, Side], ...] = (("left", "right"), ("right", "left"))
        for s, other in opposite:
            if not in_scope[s] and in_scope[other]:
                notes.append(
                    f"{sources[s].get('name', s)} ({s}) has no row in scope"
                    + (f" ({outside[s]} outside the period)" if outside[s] else "")
                    + f": every {other} row is unmatched. Check that export and the period."
                )
    return {
        "schema": SCHEMA,
        "status": status_of(rejected=bool(rejected), in_scope=len(entries), unmatched=len(result.unmatched)),
        "sources": {
            s: {**sources[s], "rows": sum(e.side == s for e in counted) + sum(r.side == s for r in rejected)}
            for s in SIDES
        },
        "settings": settings,
        "counts": {
            "matched_groups": len(result.matches),
            "by_rule": dict(sorted(by_rule.items())),
            "unmatched_left": sum(e.side == "left" for e in result.unmatched),
            "unmatched_right": sum(e.side == "right" for e in result.unmatched),
            "review": len(result.review),
            "rejected": len(rejected),
            "excluded": len(excluded),
        },
        "totals": totals,
        "matches": [
            {
                "rule": m.rule,
                "currency": (m.left or m.right)[0].currency,
                "amount": format_minor(
                    0 if m.rule == "reversal" else sum(e.amount for e in m.left),
                    places((m.left or m.right)[0].currency),
                ),
                "left": [_row(e, places, keys if m.decision else None) for e in m.left],
                "right": [_row(e, places, keys if m.decision else None) for e in m.right],
                "references": sorted({e.reference for e in m.left + m.right if e.reference}),
                "days_apart": _days_apart(m),
                **({"decision": _decision(m.decision)} if m.decision else {}),
            }
            for m in result.matches
        ],
        "unmatched": items,
        "review": [
            {
                "kind": r.kind,
                "detail": r.detail,
                "left": [_entry(e, places, keys) for e in r.left],
                "right": [_entry(e, places, keys) for e in r.right],
            }
            for r in result.review
        ],
        "rejected": [{"side": r.side, "row": r.row, "reason": r.reason} for r in rejected],
        "excluded": [_entry(e, places) for e in excluded],
        "notes": notes,
    }


def _decision(d: Decision) -> dict[str, Any]:
    return {"id": d.id, "note": d.note, "decided_at": d.decided_at}


def decision_rows(
    report: dict[str, Any], left: Sequence[str], right: Sequence[str]
) -> dict[Side, list[dict[str, Any]]]:
    """The unmatched rows of ``report`` with these keys, by side. ReconcileError when a key is not an
    unmatched row of that side (already matched, from the other file, or not in this report) or repeats."""
    unmatched = {(r.get("side"), r.get("key")): r for r in report.get("unmatched") or [] if r.get("key")}
    out: dict[Side, list[dict[str, Any]]] = {"left": [], "right": []}
    for side, keys in (("left", left), ("right", right)):
        if len(set(keys)) != len(keys):
            raise ReconcileError("a row is chosen twice")
        for k in keys:
            row = unmatched.get((side, k))
            if row is None:
                raise ReconcileError(f"a chosen {side} row is not an unmatched row of this report")
            out[side].append(row)  # type: ignore[index]
    return out


def apply_decision(report: dict[str, Any], decision: Decision) -> dict[str, Any]:
    """``report`` with ``decision``'s rows moved from unmatched (and review) to a ``manual`` match, and its
    counts, tie-out and status recomputed. ReconcileError when the rows don't qualify (``decision_problem``)."""
    rows = decision_rows(report, decision.left, decision.right)
    problem = decision_problem(
        *([(r.get("currency") or "", Decimal(r["amount"])) for r in rows[s]] for s in SIDES)
    )
    if problem is not None:
        raise ReconcileError(problem)
    chosen = {(r["side"], r["key"]) for s in SIDES for r in rows[s]}
    out = dict(report)
    out["unmatched"] = [r for r in report["unmatched"] if (r.get("side"), r.get("key")) not in chosen]
    review = []
    for item in report.get("review") or []:
        kept = {s: [r for r in item[s] if (r.get("side"), r.get("key")) not in chosen] for s in SIDES}
        # An item about rows on both sides (ambiguous, partial, currency) that lost one side is settled: what
        # is left is plainly unmatched. A one-sided item (a duplicate) stays while its row does.
        both_before = bool(item["left"]) and bool(item["right"])
        if (kept["left"] and kept["right"]) or (not both_before and (kept["left"] or kept["right"])):
            review.append({**item, **kept})
    out["review"] = review
    currency = rows["left"][0].get("currency") or ""
    dates = [dt.date.fromisoformat(r["date"]) for s in SIDES for r in rows[s] if r.get("date")]

    def bare(r: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in r.items() if k not in ("side", "currency", "category")}  # (key kept: undo)

    out["matches"] = [
        *report["matches"],
        {
            "rule": "manual",
            "currency": currency,
            "amount": rows["left"][0]["amount"] if len(rows["left"]) == 1 else _sum_text(rows["left"]),
            "left": [bare(r) for r in rows["left"]],
            "right": [bare(r) for r in rows["right"]],
            "references": sorted({r["reference"] for s in SIDES for r in rows[s] if r.get("reference")}),
            "days_apart": (max(dates) - min(dates)).days if dates else None,
            "decision": _decision(decision),
        },
    ]
    return _recount(report, out, currency)


def _sum_text(rows: Sequence[dict[str, Any]]) -> str:
    amounts = [Decimal(r["amount"]) for r in rows]
    places = max((-a.as_tuple().exponent for a in amounts), default=0)  # type: ignore[operator]
    return f"{sum(amounts, Decimal(0)):.{places}f}"


def _recount(report: dict[str, Any], out: dict[str, Any], currency: str) -> dict[str, Any]:
    """``out`` (``report`` with matches and unmatched rows changed) with ``currency``'s tie-out, the counts
    and the status recomputed from its rows."""
    totals = []
    for t in report["totals"]:
        if t["currency"] != currency:
            totals.append(t)
            continue
        places = int(t.get("decimals", 2))
        open_ = {
            s: [r for r in out["unmatched"] if r["side"] == s and (r.get("currency") or "") == currency]
            for s in SIDES
        }
        ul, ur = (sum((Decimal(r["amount"]) for r in open_[s]), Decimal(0)) for s in SIDES)
        difference = Decimal(t["left"]) - Decimal(t["right"])
        totals.append(
            {
                **t,
                "unmatched_left": f"{ul:.{places}f}",
                "unmatched_right": f"{ur:.{places}f}",
                "balanced": difference == ul - ur,
            }
        )
    out["totals"] = totals
    by_rule: dict[str, int] = defaultdict(int)
    for m in out["matches"]:
        by_rule[m["rule"]] += 1
    out["counts"] = {
        **report["counts"],
        "matched_groups": len(out["matches"]),
        "by_rule": dict(sorted(by_rule.items())),
        "unmatched_left": sum(r["side"] == "left" for r in out["unmatched"]),
        "unmatched_right": sum(r["side"] == "right" for r in out["unmatched"]),
        "review": len(out.get("review") or []),
    }
    out["status"] = status_of(
        rejected=bool(report.get("rejected")),
        in_scope=sum(len(m["left"]) + len(m["right"]) for m in out["matches"]) + len(out["unmatched"]),
        unmatched=len(out["unmatched"]),
    )
    return out


def revoke_decision(report: dict[str, Any], decision_id: str) -> dict[str, Any]:
    """``report`` with the manual match of ``decision_id`` undone: its rows back among the unmatched, the
    tie-out, counts and status recomputed. (Review items come back with the next run.) ReconcileError when
    the report has no such match, or its rows can't be identified."""
    found = [m for m in report.get("matches") or [] if (m.get("decision") or {}).get("id") == decision_id]
    if not found:
        raise ReconcileError(f"no match by hand {decision_id!r} in this report")
    m = found[0]
    rows = [{**r, "side": side, "currency": m.get("currency") or ""} for side in SIDES for r in m[side]]
    if any(not r.get("key") for r in rows):
        raise ReconcileError("this match's rows can't be identified; reconcile the files again first")
    for r in rows:
        if _CHARGE.search(f"{r.get('reference') or ''} {r.get('description') or ''}"):
            r["category"] = "charge"
    out = dict(report)
    out["matches"] = [x for x in report["matches"] if x is not m]
    out["unmatched"] = sorted([*report["unmatched"], *rows], key=lambda r: (r["side"], r["row"]))
    return _recount(report, out, m.get("currency") or "")
