"""A reconciliation's review: dispositions of its open items, sign-off, and the workpaper.

The engine (``rein.reconcile``) matches; the tool (``rein.tools.reconcile``) saves the report and the
matches a person makes by hand. This module records what a person concludes about what is left, in
``.rein/reconciliations/review.jsonl`` (append-only, one JSON object a line, the newest word wins):

* ``disposition``: an open row is a timing difference, needs an adjustment, is the other side's error, or
  is being investigated (``rein.reconcile.DISPOSITIONS``), with a reason. Keyed like a decision, by the two
  files and the row's key (``engine.row_keys``), so it carries over to later runs of the same files while
  the row is still open.
* ``signoff``: the report is done, once ``engine.close_summary`` finds nothing in the way. It pins the
  SHA-256 of the report file: a report changed afterwards (a match by hand undone, ...) reads as changed
  since sign-off, never as signed off.
* ``reopen``: the sign-off is withdrawn, with a reason.

A signed-off report is closed: no match by hand, undo or disposition changes it until it is reopened
(``ensure_open``). Only a person does any of this, through the web UI; the model can read the report but
has no tool that writes here. Every record also goes to the audit trail (``rein.web.panels``).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import logging
import os
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rein import reconcile as engine
from rein.paths import atomic_write, open_for_write
from rein.tools import reconcile as store

log = logging.getLogger(__name__)

REVIEW_FILE = "review.jsonl"
MAX_NOTE = 500
MAX_KEYS = 500  # rows in one disposition or one selection
FILTERS = ("open", "explained", "all")


class ReviewError(ValueError):
    """The review action can't be taken; the message says why, for the person who tried."""


# ---------------------------------------------------------------------------- the journal


@dataclass
class Journal:
    dispositions: dict[tuple[str, str, str, str], dict[str, Any]] = field(default_factory=dict)  # the latest
    history: dict[tuple[str, str, str, str], list[dict[str, Any]]] = field(
        default_factory=dict
    )  # all, in order
    signoffs: dict[str, dict[str, Any]] = field(default_factory=dict)  # report -> its latest signoff/reopen

    def history_for(self, left_file: str, right_file: str) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """(side, key) -> every disposition recorded for the row (cleared ones included), oldest first."""
        return {
            (side, key): h
            for (lf, rf, side, key), h in self.history.items()
            if lf == left_file and rf == right_file
        }

    def for_files(self, left_file: str, right_file: str) -> dict[tuple[str, str], dict[str, Any]]:
        """(side, key) -> the disposition record, for one pair of files (cleared ones left out)."""
        return {
            (side, key): r
            for (lf, rf, side, key), r in self.dispositions.items()
            if lf == left_file and rf == right_file and r.get("disposition")
        }


def _journal_path(root: Path) -> Path:
    return root / store.REPORTS / REVIEW_FILE


_cache: dict[Path, tuple[tuple[int, int, int], Journal]] = {}
_cache_lock = threading.Lock()
# Held from the check to the write of anything that changes a report or its review (here, and around the
# matches by hand in rein.web.panels), so a sign-off can't be overtaken by a change it didn't see.
write_lock = threading.RLock()


def load_journal(root: Path) -> Journal:
    """The journal as it stands (empty when there is none). A malformed line is skipped and logged: one bad
    line must not hide every other conclusion."""
    path = _journal_path(root)
    if path.is_symlink() or not path.is_file():
        return Journal()
    try:
        st = path.stat()
    except OSError:
        return Journal()
    version = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        hit = _cache.get(path)
    if hit is not None and hit[0] == version:
        return hit[1]
    j = Journal()
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
            kind = r["kind"]
            if kind == "disposition":
                k = (str(r["left_file"]), str(r["right_file"]), str(r["side"]), str(r["key"]))
                j.dispositions[k] = r
                j.history.setdefault(k, []).append(r)
            elif kind in ("signoff", "reopen"):
                j.signoffs[str(r["report"])] = r
            else:
                raise ValueError(f"unknown kind {kind!r}")
        except (ValueError, KeyError, TypeError) as e:
            log.warning("skipping line %d of %s: %s", n, path, e)
    with _cache_lock:
        if len(_cache) >= 16:
            _cache.pop(next(iter(_cache)))
        _cache[path] = (version, j)
    return j


def _append(root: Path, *records: dict[str, Any]) -> None:
    """Add ``records`` to the journal in one write: a disposition of many rows is recorded whole or not."""
    store._reports_dir(root)  # real folders inside the project (UnsafePath otherwise)
    data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode("utf-8")
    fd = open_for_write(_journal_path(root), append=True)
    with os.fdopen(fd, "ab") as f:
        f.write(data)


def _row_id(r: dict[str, Any]) -> tuple[str, str] | None:
    """(side, key) of a row, or None for a row without a key (an old report's), which nothing can name."""
    key = r.get("key")
    return (str(r.get("side")), str(key)) if key else None


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _note(note: str, required: bool) -> str:
    note = " ".join(note.split())
    if required and not note:
        raise ReviewError("give a reason: it is recorded with the decision")
    if len(note) > MAX_NOTE:
        raise ReviewError(f"keep the reason under {MAX_NOTE} characters")
    return note


# ---------------------------------------------------------------------------- reports


def _report(root: Path, rel: str) -> tuple[Path, str, dict[str, Any]]:
    path = store.report_path(root, rel)
    head = store.report_head(path) if path is not None else None
    if path is None or head is None:
        raise ReviewError(f"{rel} is not a reconciliation report of this project")
    return path, path.relative_to(root.resolve()).as_posix(), head


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


_digests: dict[Path, tuple[tuple[int, int, int], str]] = {}


def _digest_cached(path: Path) -> str:
    st = path.stat()
    version = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        hit = _digests.get(path)
    if hit is not None and hit[0] == version:
        return hit[1]
    d = digest(path)
    with _cache_lock:
        if len(_digests) >= 64:
            _digests.pop(next(iter(_digests)))
        _digests[path] = (version, d)
    return d


def signoff_state(journal: Journal, rel: str, path: Path) -> dict[str, Any]:
    """``signed_off`` (and by whom, when, why), ``changed`` (signed off, but the report changed since: the
    sign-off no longer covers it) or ``open`` (never signed off, or reopened)."""
    r = journal.signoffs.get(rel)
    if r is None or r["kind"] == "reopen":
        return {"state": "open", "reopened": r}
    state = "signed_off" if _digest_cached(path) == r.get("digest") else "changed"
    return {"state": state, "by": r.get("by"), "at": r.get("at"), "note": r.get("note")}


def ensure_open(root: Path, rel: str) -> None:
    """ReviewError when the report ``rel`` is signed off: it must be reopened before anything changes it."""
    path = store.report_path(root, rel)
    if path is None:
        return  # (the caller reports the missing report)
    shown = path.relative_to(root.resolve()).as_posix()
    if signoff_state(load_journal(root), shown, path)["state"] == "signed_off":
        raise ReviewError("this reconciliation is signed off: reopen it before changing it")


def _files(head: dict[str, Any]) -> tuple[str, str]:
    src = head.get("sources") or {}
    return str((src.get("left") or {}).get("file") or ""), str((src.get("right") or {}).get("file") or "")


def _review_notes(path: Path) -> dict[tuple[str, str], list[dict[str, str]]]:
    """(side, key) -> the review notes that name the row: their kind (ambiguous, partial, ...) and the
    engine's detail (why: "2 candidates within 3 days", ...)."""
    out: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    for item in store.iter_rows(path, "review"):
        note = {"kind": str(item.get("kind")), "detail": str(item.get("detail") or "")}
        for side in engine.SIDES:
            for r in item.get(side) or []:
                if r.get("key") and note not in out[(side, r["key"])]:
                    out[(side, r["key"])].append(note)
    return out


Version = tuple[int, int, int]  # a file's (inode, mtime_ns, size): a replaced or appended file is another
_derived: dict[
    tuple[Path, Version], dict[str, Any]
] = {}  # per report version: its review notes, manual matches
_summaries: dict[tuple[Path, Version, Version], dict[str, Any]] = {}  # per report and journal version


def _version(path: Path) -> Version:
    try:
        st = path.stat()
    except OSError:
        return (0, 0, 0)
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _bounded_put(cache: dict[Any, Any], key: Any, value: Any, size: int = 8) -> Any:
    with _cache_lock:
        if key not in cache and len(cache) >= size:
            cache.pop(next(iter(cache)))
        cache[key] = value
    return value


def _report_parts(path: Path) -> dict[str, Any]:
    """What the workspace shows of a report besides the page of rows, read once per version of the file: the
    review notes per row and the matches made by hand (a report of 200,000 matches is read once, not on
    every click)."""
    key = (path, _version(path))
    with _cache_lock:
        hit = _derived.get(key)
    if hit is not None:
        return hit
    manual = [m for m in store.iter_rows(path, "matches") if m.get("decision")]
    return _bounded_put(_derived, key, {"notes": _review_notes(path), "manual": manual})


def _summary(
    root: Path, path: Path, head: dict[str, Any], disp: dict[tuple[str, str], dict[str, Any]]
) -> dict[str, Any]:
    """engine.close_summary of the report, once per version of the report and of the journal."""
    key = (path, _version(path), _version(_journal_path(root)))
    with _cache_lock:
        hit = _summaries.get(key)
    if hit is not None:
        return hit
    summary = engine.close_summary(
        head, store.iter_rows(path, "unmatched"), {k: v["disposition"] for k, v in disp.items()}
    )
    return _bounded_put(_summaries, key, summary)


HISTORY_SHOWN = 20  # dispositions of one row shown with it, newest first


def _item(
    r: dict[str, Any], disp: dict[str, Any] | None, notes: list[dict[str, str]], history: list[dict[str, Any]]
) -> dict[str, Any]:
    """An unmatched row with its evidence: what it says (the report's fields: file, row, date, reference,
    description, amount), why the rules left it open (``review``), what a person concluded (``disposition``,
    its reason, who and when) and every earlier conclusion (``history``)."""
    return {
        **r,
        "disposition": disp.get("disposition") if disp else None,
        "disposition_note": disp.get("note") if disp else None,
        "disposed_at": disp.get("at") if disp else None,
        "disposed_by": disp.get("by") if disp else None,
        "review": notes,
        "history": [
            {k: h.get(k) for k in ("disposition", "note", "at", "by")}
            for h in reversed(history[-HISTORY_SHOWN:])
        ],
    }


def _status(d: dict[str, Any] | None) -> str:
    v = d.get("disposition") if d else None
    return "explained" if v in engine.EXPLAINED else "investigating" if v == "investigate" else "open"


# ---------------------------------------------------------------------------- what the workspace shows


def runs(root: Path, limit: int = 100) -> list[dict[str, Any]]:
    """The project's saved reconciliations, newest first: what each compared and where it stands."""
    journal = load_journal(root)
    out = []
    for path in store.report_files(root)[:limit]:
        head = store.report_head(path)
        if head is None:
            continue
        rel = path.relative_to(root.resolve()).as_posix()
        src = head.get("sources") or {}
        counts = head.get("counts") or {}
        try:
            modified = path.stat().st_mtime
            state = signoff_state(journal, rel, path)
        except OSError:  # removed meanwhile
            continue
        out.append(
            {
                "report": rel,
                "left": (src.get("left") or {}).get("name"),
                "right": (src.get("right") or {}).get("name"),
                "status": head.get("status"),
                "open": (counts.get("unmatched_left") or 0) + (counts.get("unmatched_right") or 0),
                "review": counts.get("review") or 0,
                "matched": counts.get("matched_groups") or 0,
                "period": [
                    head.get("settings", {}).get("period_start"),
                    head.get("settings", {}).get("period_end"),
                ],
                "modified": modified,
                "signoff": state["state"],
            }
        )
    return out


def view(root: Path, rel: str, which: str = "open", offset: int = 0, limit: int = 100) -> dict[str, Any]:
    """One report as the workspace shows it: its head, sign-off state and readiness, and one page of its
    unmatched rows (``which``: open ones, i.e. without an explaining disposition; explained ones; all),
    each with its evidence (``_item``); and the matches made by hand."""
    if which not in FILTERS:
        raise ReviewError(f"which is one of {', '.join(FILTERS)}")
    offset, limit = max(0, offset), max(1, min(limit, store.PAGE_MAX))
    path, rel, head = _report(root, rel)
    journal = load_journal(root)
    disp = journal.for_files(*_files(head))
    parts = _report_parts(path)
    notes = parts["notes"]
    history = journal.history_for(*_files(head))
    summary = _summary(root, path, head, disp)
    items, total = [], 0
    for r in store.iter_rows(path, "unmatched"):
        k = _row_id(r)
        d = disp.get(k) if k else None
        if which != "all" and (_status(d) == "explained") != (which == "explained"):
            continue
        if offset <= total < offset + limit:
            items.append(_item(r, d, notes.get(k, []) if k else [], history.get(k, []) if k else []))
        total += 1
    manual = parts["manual"]
    return {
        "report": rel,
        "head": {k: v for k, v in head.items() if k != "lengths"},
        "lengths": head["lengths"],
        "signoff": signoff_state(journal, rel, path),
        "summary": summary,
        "items": {"which": which, "offset": offset, "total": total, "rows": items},
        "manual": manual[:200],
        "dispositions": engine.DISPOSITIONS,
    }


# ---------------------------------------------------------------------------- what a person decides


def _dispose(
    root: Path, rel: str, rows: list[tuple[str, str]], disposition: str | None, note: str
) -> dict[str, Any]:
    """Record ``disposition`` (None: clear it) for unmatched rows (side, key) of the report ``rel``. Every
    row must be an unmatched row of this report. Returns the record written (one per row)."""
    if disposition is not None and disposition not in engine.DISPOSITIONS:
        raise ReviewError(f"disposition is one of {', '.join(engine.DISPOSITIONS)}")
    if not rows:
        raise ReviewError("choose at least one row")
    if len(rows) > MAX_KEYS or len(set(rows)) != len(rows):
        raise ReviewError(f"choose at most {MAX_KEYS} different rows")
    note = _note(note, required=disposition is not None)
    path, rel, head = _report(root, rel)
    ensure_open(root, rel)
    wanted = set(rows)
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for r in store.iter_rows(path, "unmatched"):
        k = _row_id(r)
        if k is not None and k in wanted:
            found[k] = r
    if len(found) != len(wanted):
        raise ReviewError("a chosen row is not an unmatched row of this report (reload: it may have changed)")
    left_file, right_file = _files(head)
    at, by = _now(), store.who()
    records = []
    for side, key in rows:
        r = found[(side, key)]
        rec = {
            "kind": "disposition",
            "left_file": left_file,
            "right_file": right_file,
            "side": side,
            "key": key,
            "row": r.get("row"),
            "amount": r.get("amount"),
            "currency": r.get("currency") or "",
            "disposition": disposition,
            "note": note,
            "at": at,
            "by": by,
            "report": rel,
        }
        records.append(rec)
    _append(root, *records)
    return {
        "count": len(records),
        "disposition": disposition,
        "note": note,
        "rows": [r["row"] for r in records],
    }


def _sign_off(root: Path, rel: str, note: str) -> dict[str, Any]:
    """Sign the report off, once nothing stands in the way (``engine.close_summary``)."""
    note = _note(note, required=False)
    path, rel, head = _report(root, rel)
    journal = load_journal(root)
    if signoff_state(journal, rel, path)["state"] == "signed_off":
        raise ReviewError("already signed off")
    disp = journal.for_files(*_files(head))
    summary = engine.close_summary(
        head, store.iter_rows(path, "unmatched"), {k: v["disposition"] for k, v in disp.items()}
    )
    if not summary["ready"]:
        raise ReviewError("not ready to sign off: " + "; ".join(summary["blockers"]))
    record = {
        "kind": "signoff",
        "report": rel,
        "digest": digest(path),
        "note": note,
        "at": _now(),
        "by": store.who(),
    }
    _append(root, record)
    return record


def _reopen(root: Path, rel: str, note: str) -> dict[str, Any]:
    """Withdraw the report's sign-off, with the reason."""
    note = _note(note, required=True)
    path, rel, _head = _report(root, rel)
    if signoff_state(load_journal(root), rel, path)["state"] == "open":
        raise ReviewError("this reconciliation is not signed off")
    record = {"kind": "reopen", "report": rel, "note": note, "at": _now(), "by": store.who()}
    _append(root, record)
    return record


def dispose(
    root: Path, rel: str, rows: list[tuple[str, str]], disposition: str | None, note: str
) -> dict[str, Any]:
    with write_lock:
        return _dispose(root, rel, rows, disposition, note)


def sign_off(root: Path, rel: str, note: str) -> dict[str, Any]:
    with write_lock:
        return _sign_off(root, rel, note)


def reopen(root: Path, rel: str, note: str) -> dict[str, Any]:
    with write_lock:
        return _reopen(root, rel, note)


# ---------------------------------------------------------------------------- the agent's view of a selection

MAX_CONTEXT_ROWS = 50


def context_text(root: Path, rel: str, rows: list[tuple[str, str]]) -> tuple[str, str]:
    """What the model is told about the workspace with a prompt: which report is open and, for the rows
    selected in it (at most MAX_CONTEXT_ROWS), what each says and where it stands. Built from the saved
    report (already redacted) and the journal, never from text the page sent. Returns (text for the model,
    a short label for the person)."""
    path, rel, head = _report(root, rel)
    rows = rows[:MAX_CONTEXT_ROWS]
    wanted = set(rows)
    disp = load_journal(root).for_files(*_files(head))
    notes = _report_parts(path)["notes"] if wanted else {}  # (read once per version of the report)
    src = head.get("sources") or {}
    names: dict[str, str] = {s: str((src.get(s) or {}).get("name") or s) for s in engine.SIDES}
    lines = []
    for r in store.iter_rows(path, "unmatched") if wanted else ():
        k = _row_id(r)
        if k is None or k not in wanted:
            continue
        d = disp.get(k)
        state = d["disposition"] if d else "no disposition"
        why = "; ".join(f"{n['kind']} ({n['detail']})" for n in notes.get(k, []))
        review = f", review: {why}" if why else ""
        amount = f"{r.get('amount')} {r.get('currency') or ''}".strip()
        what = " · ".join(
            str(x)
            for x in (
                r.get("date") or "no date",
                r.get("reference") or "no reference",
                amount,
                r.get("description"),
            )
            if x
        )
        lines.append(f"- {names[k[0]]} row {r.get('row')}: {what} ({state}{review})")
    counts = head.get("counts") or {}
    open_rows = (counts.get("unmatched_left") or 0) + (counts.get("unmatched_right") or 0)
    body = [
        f"The person has the reconciliation workspace open on {rel}: {names['left']} vs {names['right']}, "
        f"status {head.get('status')}, {open_rows} unmatched rows, {counts.get('review') or 0} to review. "
        "Read the report with read_file for detail; matches by hand, dispositions and sign-off are theirs "
        "to make in the workspace.",
    ]
    if lines:
        body += [f"Rows they selected ({len(lines)}):", *lines]
    # Escaped: a file name or a row's description (a repository can ship either) can't add an attribute or
    # close the block early.
    inner = html.escape("\n".join(body), quote=False)
    text = f'<workspace name="reconciliation" report="{html.escape(rel)}">\n{inner}\n</workspace>'
    label = (
        f"{len(lines)} selected row{'s' * (len(lines) != 1)}"
        if lines
        else f"{names['left']} ↔ {names['right']}"
    )
    return text, label


# ---------------------------------------------------------------------------- the workpaper


def _md_cell(v: Any) -> str:
    return str(v if v is not None else "").replace("|", "\\|").replace("\n", " ")


def workpaper(root: Path, rel: str) -> Path:
    """Write the report's workpaper (Markdown, next to the report): the tie-out per currency, the reconciling
    items by disposition with their reasons, the matches by rule and by hand, the open items, and the
    sign-off. Everything in it comes from the saved report and the journal."""
    path, rel, head = _report(root, rel)
    journal = load_journal(root)
    disp = journal.for_files(*_files(head))
    src = head.get("sources") or {}
    left, right = ((src.get(s) or {}).get("name") or s for s in engine.SIDES)
    summary = engine.close_summary(
        head, store.iter_rows(path, "unmatched"), {k: v["disposition"] for k, v in disp.items()}
    )
    state = signoff_state(journal, rel, path)
    out = [
        f"# Reconciliation workpaper: {left} vs {right}",
        "",
        f"Report: `{rel}` · status **{head.get('status')}** · written {_now()}",
    ]
    settings = head.get("settings") or {}
    if settings.get("period_start") or settings.get("period_end"):
        out.append(f"Period: {settings.get('period_start') or '…'} to {settings.get('period_end') or '…'}")
    out += [
        "",
        "## Tie-out",
        "",
        f"| Currency | {left} | {right} | Difference | Unmatched {left} | Unmatched {right} | Ties out |",
        "|---|--:|--:|--:|--:|--:|---|",
    ]
    for t in head.get("totals") or []:
        out.append(
            f"| {t.get('currency') or '—'} | {t['left']} | {t['right']} | {t['difference']} | "
            f"{t['unmatched_left']} | {t['unmatched_right']} | {'yes' if t.get('balanced') else 'NO'} |"
        )
    counts = head.get("counts") or {}
    by_rule = counts.get("by_rule") or {}
    out += [
        "",
        "## Matched",
        "",
        f"{counts.get('matched_groups', 0)} groups: "
        + (", ".join(f"{k} {v}" for k, v in by_rule.items()) or "none"),
    ]
    manual = [m for m in store.iter_rows(path, "matches") if m.get("decision")]
    if manual:
        out += ["", "Matched by hand:", ""]
        for m in manual:
            rows_l = ", ".join(str(r.get("row")) for r in m.get("left") or [])
            rows_r = ", ".join(str(r.get("row")) for r in m.get("right") or [])
            out.append(
                f"- {left} rows {rows_l} = {right} rows {rows_r}: {m.get('amount')} {m.get('currency') or ''} — {m['decision'].get('note')} ({m['decision'].get('decided_at')})"
            )
    out += ["", "## Reconciling items", ""]
    groups: dict[str, list[tuple[dict[str, Any], dict[str, Any] | None]]] = defaultdict(list)
    for r in store.iter_rows(path, "unmatched"):
        k = _row_id(r)
        d = disp.get(k) if k else None
        groups[d["disposition"] if d else "open"].append((r, d))
    if not groups:
        out.append("None: every row matched.")
    for name in [*engine.DISPOSITIONS, "open"]:
        items = groups.get(name)
        if not items:
            continue
        title = engine.DISPOSITIONS.get(name, "Open: no disposition")
        out += [
            f"### {title} ({len(items)})",
            "",
            "| File | Row | Date | Reference | Amount | Reason |",
            "|---|--:|---|---|--:|---|",
        ]
        for r, d in items:
            side_name = left if r.get("side") == "left" else right
            amount = f"{r.get('amount')} {r.get('currency') or ''}".strip()
            out.append(
                f"| {_md_cell(side_name)} | {r.get('row')} | {_md_cell(r.get('date'))} | {_md_cell(r.get('reference'))} | "
                f"{_md_cell(amount)} | {_md_cell(d.get('note') if d else '')} |"
            )
        out.append("")
    if summary["by_disposition"]:
        out += ["Totals of the explained items:", ""]
        for name, per in summary["by_disposition"].items():
            for cur, v in per.items():
                out.append(
                    f"- {engine.DISPOSITIONS[name]}, {cur or 'no currency'}: {left} {v['left']}, {right} {v['right']} ({v['count']} rows)"
                )
        out.append("")
    out += ["## Sign-off", ""]
    if state["state"] == "signed_off":
        out.append(
            f"Signed off by {state['by']} on {state['at']}"
            + (f": {state['note']}" if state.get("note") else ".")
        )
    elif state["state"] == "changed":
        out.append(
            f"Signed off by {state['by']} on {state['at']}, but the report changed afterwards: the sign-off does not cover it."
        )
    else:
        out.append("Not signed off. " + ("; ".join(summary["blockers"]) or "Ready to sign off."))
    target = path.with_name(path.stem + ".workpaper.md")
    atomic_write(target, ("\n".join(out).rstrip() + "\n").encode("utf-8"))
    return target
