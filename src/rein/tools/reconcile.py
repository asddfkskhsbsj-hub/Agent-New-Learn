"""reconcile: match two CSV/TSV files of transactions with the deterministic engine in ``rein.reconcile``.

The model chooses the files and the settings; the matching, the arithmetic and the tie-out are code.
The answer is the report: which rows matched under which rule, what is unmatched, what needs review and
why, the totals per currency. It is returned as a digest, shown in the UI (``display`` kind
``reconciliation``) and saved as JSON under ``.rein/reconciliations/`` (redacted like everything else a
tool saves), so a reviewer can check every row against its file.

What the rules leave open, a person can match in the web UI (``resolve``): the rows' amounts and currency
must agree and a reason is required. The decision is recorded in ``.rein/reconciliations/decisions.jsonl``
and the report is updated; later runs of the same two files apply it again while its rows are there (rows
are found by ``engine.row_keys``, keyed with this project's ``.key``). The model can't make one.

Reading the files is gated as ``read_file`` is: inside the workspace it is allowed, outside it or for a
file that looks secret it asks, and ``read_file(...)`` allow and deny rules apply (``rule_name``).
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import datetime as dt
import io
import json
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from rein import reconcile as engine
from rein import textio
from rein.core.permissions import Decision, PermissionCheck
from rein.paths import atomic_write, open_for_write, project_state_dir, state_dir
from rein.tools.base import Tool, ToolContext, ToolResult, error

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 20 << 20
MAX_ROWS = 200_000
MAX_SHOWN_REPORT = 8 << 20  # a saved report larger than this isn't rebuilt as a view (a month's is KBs)
_SHOWN = 40  # rows of each list in the digest for the model
_DISPLAYED = 200  # rows of each list in the UI's view (the saved report has them all)
_DELIMITERS = (",", ";", "\t", "|")


class ColumnsInput(BaseModel):
    amount: str | None = Field(None, description="Signed amount column.")
    debit: str | None = Field(None, description="Debit (money out) column, instead of amount.")
    credit: str | None = Field(None, description="Credit (money in) column, instead of amount.")
    date: str | None = None
    reference: str | None = Field(None, description="Invoice number, payment reference or document id.")
    currency: str | None = None
    description: str | None = None


class ReconcileInput(BaseModel):
    left: str = Field(description="First file (CSV or TSV with a header row), e.g. the bank statement.")
    right: str = Field(description="Second file, e.g. the ledger export.")
    left_columns: ColumnsInput | None = Field(
        None,
        description="Column names in the left file, when they aren't recognized (date, amount, reference...).",
    )
    right_columns: ColumnsInput | None = None
    left_negate: bool = Field(False, description="Flip the sign of the left file's amounts.")
    right_negate: bool = Field(
        False,
        description="Flip the sign of the right file's amounts (a ledger that records the bank's view negated).",
    )
    date_window_days: int = Field(
        3, ge=0, le=31, description="How far apart dates may be for amount+date matching."
    )
    decimals: int = Field(
        2,
        ge=0,
        le=6,
        description="Decimal places for rows without a currency (files without a currency column or "
        "default_currency). Rows with a currency use its ISO 4217 places (JPY 0, USD 2, KWD 3), so one file "
        "can mix currencies.",
    )
    currency_decimals: dict[str, int] = Field(
        default_factory=dict,
        description="Decimal places by currency code where a file differs from ISO 4217 or uses a code it "
        'doesn\'t have (crypto, internal units), e.g. {"BTC": 8}.',
        max_length=50,
    )
    decimal_separator: Literal[".", ","] = Field(".", description="',' for amounts written 1.234,56.")
    date_format: str | None = Field(
        None, description="strptime format when dates aren't ISO (YYYY-MM-DD), e.g. %d/%m/%Y.", max_length=40
    )
    period_start: dt.date | None = Field(
        None, description="Only rows dated on or after this day (YYYY-MM-DD)."
    )
    period_end: dt.date | None = Field(None, description="Only rows dated on or before this day.")
    default_currency: str = Field(
        "", description="Currency of files without a currency column, e.g. USD.", max_length=8
    )
    delimiter: Literal[",", ";", "\t", "|"] | None = Field(
        None,
        description="Column separator, when the header doesn't show it (default: guessed from the header).",
    )


class Reconcile(Tool):
    name = "reconcile"
    description = (
        "Reconcile two transaction files (CSV/TSV), such as a bank statement against a ledger export: exact "
        "amounts, rule-based matching (reference+amount, reversal, split, amount+date within a window, "
        "combination), unmatched rows, rows needing review (ambiguous, partial, duplicate, currency mismatch) "
        "and the tie-out per currency. Call it instead of comparing rows yourself; report its numbers and row "
        "references as they are, and never resolve an item it lists for review by guessing. The report is "
        "saved under .rein/reconciliations/."
    )
    Input = ReconcileInput
    read_only = False  # it saves its report (inside .rein/ only)
    plan_safe = True
    rule_kind = "path"
    rule_name = "read_file"  # reading the two files is governed by read_file's rules

    def label(self, args: ReconcileInput) -> str:
        return f"reconcile({args.left} vs {args.right})"

    def permission(self, args: ReconcileInput, ctx: ToolContext) -> PermissionCheck:
        from rein.tools.fs import _read_check

        try:
            paths = [ctx.resolve(args.left), ctx.resolve(args.right)]
        except ValueError as e:
            return PermissionCheck(Decision.DENY, reason=str(e))
        checks = [_read_check(p, ctx, "Read", "reconcile") for p in paths]
        both = [str(p) for p in paths]
        asking = [(p, c) for p, c in zip(paths, checks, strict=True) if c.decision != Decision.ALLOW]
        if not asking:
            return PermissionCheck(Decision.ALLOW, subjects=both)
        first = asking[0][1]
        # Allow rules and approvals concern the files that ask; deny rules apply to both.
        return PermissionCheck(
            first.decision,
            subjects=[str(p) for p, _ in asking],
            deny_subjects=both,
            title=first.title,
            detail=", ".join(c.detail or str(p) for p, c in asking),
            warning=first.warning,
            suggest=first.suggest,
            reason=first.reason,
        )

    async def run(self, args: ReconcileInput, ctx: ToolContext) -> ToolResult:
        if args.period_start and args.period_end and args.period_start > args.period_end:
            return error("period_start is after period_end.", summary="invalid parameters")
        try:
            report = await asyncio.to_thread(self._reconcile, args, ctx)
        except (OSError, engine.ReconcileError, csv.Error) as e:
            return error(f"reconcile: {e}", summary="failed")
        if not all(t["balanced"] for t in report["totals"]):  # an identity by construction: a bug if not
            raise AssertionError(f"reconciliation does not tie out: {report['totals']}")
        redactor = ctx.services.redactor
        saved, _ = redactor.value(report) if redactor is not None else (report, None)
        try:
            rel = _save(ctx.root, saved, args).relative_to(ctx.root).as_posix()
        except OSError as e:  # the matching stands; only the file is missing, and the digest says so
            log.warning("could not save the reconciliation report: %s", e)
            rel = f"not saved ({e.strerror or e})"
        counts = report["counts"]
        return ToolResult(
            _digest(report, rel),
            summary=f"{report['status']}: {counts['matched_groups']} matched, "
            f"{counts['unmatched_left'] + counts['unmatched_right']} unmatched, {counts['review']} to review",
            display=display(report, rel),
        )

    @staticmethod
    def _reconcile(args: ReconcileInput, ctx: ToolContext) -> dict[str, Any]:
        entries: list[engine.Entry] = []
        rejected: list[engine.Rejected] = []
        sources: dict[engine.Side, dict[str, Any]] = {}
        currency_decimals = {k.strip().upper(): v for k, v in args.currency_decimals.items()}
        places = engine.Format(decimals=args.decimals, currency_decimals=currency_decimals).places
        sides: tuple[tuple[engine.Side, str, ColumnsInput | None, bool], ...] = (
            ("left", args.left, args.left_columns, args.left_negate),
            ("right", args.right, args.right_columns, args.right_negate),
        )
        for side, raw, cols, negate in sides:
            path = ctx.resolve(raw)
            header, rows = _read_table(path, args.delimiter)
            colmap = engine.resolve_columns(header, engine.Columns(**cols.model_dump()) if cols else None)
            fmt = engine.Format(
                decimals=args.decimals,
                currency_decimals=currency_decimals,
                decimal_separator=args.decimal_separator,
                date_format=args.date_format,
                default_currency=args.default_currency.strip(),
                negate=negate,
            )
            got, bad = engine.parse_rows(side, rows, colmap, fmt)
            entries += got
            rejected += bad
            sources[side] = {
                "name": path.name,
                "file": _shown_path(path, ctx.root),
                "columns": {f: header[i] for f, i in sorted(colmap.items())},
            }
        if (args.period_start or args.period_end) and any(e.date is None for e in entries):
            raise engine.ReconcileError("a period needs a date column in both files")
        inside, excluded = engine.split_period(entries, args.period_start, args.period_end)
        keys = engine.row_keys(inside, _secret(ctx.root))
        decisions = load_decisions(ctx.root, sources["left"]["file"], sources["right"]["file"])
        result = engine.match(
            inside, date_window_days=args.date_window_days, places=places, decisions=decisions, keys=keys
        )
        settings = {
            "date_window_days": args.date_window_days,
            "decimals": args.decimals,
            "currency_decimals": {e.currency or "": places(e.currency) for e in inside},
            "decimal_separator": args.decimal_separator,
            "date_format": args.date_format,
            "period_start": args.period_start.isoformat() if args.period_start else None,
            "period_end": args.period_end.isoformat() if args.period_end else None,
            "left_negate": args.left_negate,
            "right_negate": args.right_negate,
        }
        return engine.report(
            sources, inside, rejected, excluded, result, places=places, settings=settings, keys=keys
        )


def _read_table(path: Path, delimiter: str | None = None) -> tuple[list[str], list[tuple[int, list[str]]]]:
    """The header and the (first line number, cells) of every later row of a CSV/TSV file."""
    if not path.is_file():
        raise OSError(f"no such file: {path}" if not path.exists() else f"{path} is not a regular file")
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise engine.ReconcileError(
            f"{path.name} is {size / 1e6:.1f} MB; the limit is {MAX_FILE_BYTES >> 20} MB"
        )
    decoded = textio.read_text(path)
    if not decoded.exact:
        raise engine.ReconcileError(f"{path.name} is not text in a known encoding")
    text = decoded.text.lstrip("﻿")
    first = next((line for line in text.splitlines() if line.strip()), "")
    if not first:
        raise engine.ReconcileError(f"{path.name} is empty")
    if delimiter is None:
        delimiter = "\t" if path.suffix.lower() in (".tsv", ".tab") else max(_DELIMITERS, key=first.count)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    header: list[str] | None = None
    rows: list[tuple[int, list[str]]] = []
    first_line = 1
    for cells in reader:
        start, first_line = first_line, reader.line_num + 1  # a quoted cell can span lines: cite the first
        if header is None:
            if any(c.strip() for c in cells):
                header = cells
            continue
        rows.append((start, cells))
        if len(rows) > MAX_ROWS:
            raise engine.ReconcileError(f"{path.name} has more than {MAX_ROWS} rows")
    return header or [], rows


def _shown_path(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _reports_dir(root: Path) -> Path:
    """``.rein/reconciliations``: real folders inside the project (UnsafePath if a link is in the way)."""
    project_state_dir(root)
    d = state_dir(root, Path(REPORTS).name)
    ignore = d / ".gitignore"
    if not ignore.exists() and not ignore.is_symlink():  # the reports hold transaction rows: never committed
        atomic_write(ignore, b"*\n")
    return d


def _secret(root: Path) -> bytes:
    """This project's key for row keys (created once; only rein reads it)."""
    path = _reports_dir(root) / ".key"
    try:
        key = path.read_bytes()
        if len(key) >= 32:
            return key
    except FileNotFoundError:
        pass
    key = secrets.token_bytes(32)
    atomic_write(path, key, mode=0o600)
    return key


def _decisions_path(root: Path) -> Path:
    return root / REPORTS / "decisions.jsonl"


def load_decisions(root: Path, left_file: str, right_file: str) -> list[engine.Decision]:
    """The decisions recorded for this pair of files, oldest first (a malformed line is skipped, logged)."""
    path = _decisions_path(root)
    if path.is_symlink() or not path.is_file():
        return []
    out = []
    revoked: set[str] = set()
    lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines:  # undone decisions first: a revocation is a later line about an earlier one
        with contextlib.suppress(ValueError, AttributeError):
            if (rid := json.loads(line).get("revokes")) is not None:
                revoked.add(str(rid))
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            if "revokes" in d or str(d["id"]) in revoked:
                continue
            if d["left_file"] != left_file or d["right_file"] != right_file:
                continue
            out.append(
                engine.Decision(
                    str(d["id"]),
                    tuple(map(str, d["left"])),
                    tuple(map(str, d["right"])),
                    str(d["note"]),
                    str(d["decided_at"]),
                )
            )
        except (ValueError, KeyError, TypeError) as e:
            log.warning("skipping line %d of %s: %s", n, path, e)
    return out


MAX_NOTE = 500


def resolve(
    root: Path, rel: str, left: list[str], right: list[str], note: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A person's match of unmatched rows of the saved report ``rel``: checked (unmatched rows of each side,
    one currency, equal sums, a reason), recorded for later runs, applied to the report. Returns the report's
    new view and the decision as recorded. ReconcileError says why it can't be made."""
    note = " ".join(note.split())
    if not note:
        raise engine.ReconcileError("say why these rows match: the reason is recorded with the decision")
    if len(note) > MAX_NOTE:
        raise engine.ReconcileError(f"keep the reason under {MAX_NOTE} characters")
    path = _report_file(root, rel)
    if path is None:
        raise engine.ReconcileError(f"{rel} is not a reconciliation report of this project")
    report = json.loads(path.read_text(encoding="utf-8"))
    decision = engine.Decision(
        secrets.token_hex(4),
        tuple(left),
        tuple(right),
        note,
        dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    )
    rows = engine.decision_rows(report, decision.left, decision.right)
    updated = engine.apply_decision(report, decision)  # raises when the rows don't qualify
    record = {
        "id": decision.id,
        "decided_at": decision.decided_at,
        "left_file": report["sources"]["left"]["file"],
        "right_file": report["sources"]["right"]["file"],
        "left": list(decision.left),
        "right": list(decision.right),
        "left_rows": [r["row"] for r in rows["left"]],
        "right_rows": [r["row"] for r in rows["right"]],
        "currency": rows["left"][0].get("currency") or "",
        "amount": updated["matches"][-1]["amount"],
        "note": note,
        "report": path.relative_to(root.resolve()).as_posix(),
    }
    _reports_dir(root)  # (still real folders in the project)
    # The decision first: a later run applies it even if writing the report fails.
    fd = open_for_write(_decisions_path(root), append=True)
    with os.fdopen(fd, "ab") as f:
        f.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
    atomic_write(path, json.dumps(updated, indent=1, ensure_ascii=False).encode("utf-8"))
    return display(updated, record["report"]), record


def revoke(root: Path, rel: str, decision_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Undo a match made by hand in the saved report ``rel``: recorded (so later runs don't apply it again)
    and applied to the report. Returns the report's new view and the record."""
    path = _report_file(root, rel)
    if path is None:
        raise engine.ReconcileError(f"{rel} is not a reconciliation report of this project")
    report = json.loads(path.read_text(encoding="utf-8"))
    updated = engine.revoke_decision(report, decision_id)  # raises when there's no such match
    record = {
        "revokes": decision_id,
        "decided_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "left_file": report["sources"]["left"]["file"],
        "right_file": report["sources"]["right"]["file"],
        "report": path.relative_to(root.resolve()).as_posix(),
    }
    _reports_dir(root)
    fd = open_for_write(_decisions_path(root), append=True)
    with os.fdopen(fd, "ab") as f:
        f.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
    atomic_write(path, json.dumps(updated, indent=1, ensure_ascii=False).encode("utf-8"))
    return display(updated, record["report"]), record


MAX_FULL = 20_000  # rows of each list the "show all" view sends (the report file has every one)


def full_display(root: Path, rel: str) -> dict[str, Any] | None:
    """The view of a saved report with each list up to MAX_FULL rows (``saved_display`` caps at 200)."""
    path = _report_file(root, rel)
    if path is None:
        return None
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(r, dict) or r.get("schema") != engine.SCHEMA:
        return None
    return display(r, path.relative_to(root.resolve()).as_posix(), cap=MAX_FULL)


def _save(root: Path, report: dict[str, Any], args: ReconcileInput) -> Path:
    d = _reports_dir(root)

    def slug(raw: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", Path(raw).stem.lower()).strip("-")[:30] or "file"

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = d / f"{stamp}-{secrets.token_hex(2)}-{slug(args.left)}-vs-{slug(args.right)}.json"
    atomic_write(path, json.dumps(report, indent=1, ensure_ascii=False).encode("utf-8"))
    return path


def _row(e: dict[str, Any]) -> str:
    bits = [
        f"{e['side']} row {e['row']}",
        e.get("date") or "",
        e.get("reference") or "",
        e["amount"],
        e["currency"],
    ]
    if e.get("description"):
        bits.append(e["description"][:60])
    if e.get("category"):
        bits.append(f"[{e['category']}]")
    return "  " + "  ".join(b for b in bits if b)


def _rows(items: list[dict[str, Any]]) -> str:
    return ", ".join(str(e["row"]) for e in items) or "-"


def _digest(r: dict[str, Any], rel: str) -> str:
    """What the model reads: the outcome, then each list up to _SHOWN rows."""
    src, c = r["sources"], r["counts"]
    lines = [
        f"Reconciliation {src['left']['name']} (left, {src['left']['rows']} rows) vs "
        f"{src['right']['name']} (right, {src['right']['rows']} rows): {r['status']}",
        "Matched "
        + f"{c['matched_groups']} groups"
        + (": " + ", ".join(f"{k} {v}" for k, v in c["by_rule"].items()) if c["by_rule"] else ""),
    ]
    for t in r["totals"]:
        cur = t["currency"] or "(no currency)"
        lines.append(
            f"Tie-out {cur}: left {t['left']}, right {t['right']}, difference {t['difference']} = "
            f"unmatched left {t['unmatched_left']} - unmatched right {t['unmatched_right']}"
        )

    def section(title: str, items: list[Any], fmt: Any) -> None:
        lines.append(f"{title} ({len(items)}):" if items else f"{title}: none")
        lines.extend(fmt(x) for x in items[:_SHOWN])
        if len(items) > _SHOWN:
            lines.append(f"  … {len(items) - _SHOWN} more in the report")

    section("Unmatched", r["unmatched"], _row)
    section(
        "Needs review",
        r["review"],
        lambda x: (
            f"  {x['kind']}: left rows {_rows(x['left'])}, right rows {_rows(x['right'])}: {x['detail']}"
        ),
    )
    if r["rejected"]:
        section("Rows not read", r["rejected"], lambda x: f"  {x['side']} row {x['row']}: {x['reason']}")
    if r["excluded"]:
        lines.append(f"Outside the period: {len(r['excluded'])} rows (listed in the report)")
    lines.extend(f"Note: {n}" for n in r["notes"])
    lines.append(f"Report: {rel}")
    return "\n".join(lines)


REPORTS = ".rein/reconciliations"


def display(r: dict[str, Any], rel: str, cap: int = 0) -> dict[str, Any]:
    """The UI's view (``display`` kind ``reconciliation``): the report with each list capped at
    limit rows; ``truncated`` names the lists that are longer, with their length."""
    limit = cap or _DISPLAYED
    out: dict[str, Any] = {"kind": "reconciliation", "report_path": rel, "truncated": {}}
    for k in ("status", "sources", "counts", "totals", "notes"):
        out[k] = r.get(k)
    for k in ("matches", "unmatched", "review", "rejected"):
        items = r.get(k) or []
        out[k] = items[:limit]
        if len(items) > limit:
            out["truncated"][k] = len(items)
    return out


def _report_file(root: Path, rel: str) -> Path | None:
    """``rel`` resolved, when it is a report file in ``root``'s reconciliations folder: no link on the way
    (not ``.rein``, the folder or the file itself), and inside the resolved project root."""
    real_root = root.resolve()
    reports = real_root / REPORTS
    try:
        path = (root / rel).resolve()
    except (OSError, RuntimeError):
        return None
    if path.parent != reports or path.suffix != ".json" or not path.is_file():
        return None
    if any(p.is_symlink() for p in (real_root / ".rein", reports, root / rel)):
        return None
    return path


def saved_display(root: Path, rel: str) -> dict[str, Any] | None:
    """The view of a saved report (``.rein/reconciliations/*.json`` in ``root``), or None when ``rel`` is
    not one: the web UI rebuilds a reloaded chat's view and the Artifacts preview from it."""
    path = _report_file(root, rel)
    if path is None:
        return None
    try:
        if path.stat().st_size > MAX_SHOWN_REPORT:  # parsed on the server's event loop: keep it short
            return None
        r = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(r, dict) or r.get("schema") != engine.SCHEMA:
        return None
    return display(r, path.relative_to(root.resolve()).as_posix())
