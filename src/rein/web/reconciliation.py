"""The reconciliation workspace's API: the finance pack's workbench in ``rein web``.

Reads (the list of runs, one run's view and its pages) are projections of the saved reports and the review
journal. Writes are a person's: a match by hand and its undo (``rein.tools.reconcile``), a disposition, a
sign-off and its withdrawal (``rein.reconcile_review``). Each write is redacted like anything rein saves,
refused on a signed-off report, and recorded in the audit trail as the person's (``decision: by_user``).
Every function here does file I/O and can take a moment on a large report: the server runs them in a
thread (``rein.web.server``), and ``reconcile_review.write_lock`` serializes the writes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rein import reconcile_review as review
from rein.reconcile import ReconcileError
from rein.tools import reconcile as store

if TYPE_CHECKING:
    from rein.web.controller import WebController


def _redacted(ctl: WebController, note: str) -> str:
    redactor = ctl.rt.redactor
    return redactor.text(note)[0] if redactor else note


def _audit(ctl: WebController, label: str, record: dict[str, Any], reason: str, summary: str) -> None:
    if ctl.rt.audit is not None:
        ctl.rt.audit.record(
            ctl.session.id,
            {
                "tool": "reconcile",
                "label": label,
                "input": record,
                "decision": "by_user",
                "reason": reason,
                "summary": summary,
            },
        )


def _rows(raw: Any) -> list[tuple[str, str]]:
    """[{side, key}, ...] from the page, checked: sides are left/right, keys are short strings."""
    if not isinstance(raw, list) or len(raw) > review.MAX_KEYS:
        raise ValueError(f"rows must be a list of at most {review.MAX_KEYS} rows")
    out = []
    for r in raw:
        side, key = (r.get("side"), r.get("key")) if isinstance(r, dict) else (None, None)
        if side not in ("left", "right") or not isinstance(key, str) or not 0 < len(key) <= 64:
            raise ValueError("each row is {side: left|right, key}")
        out.append((side, key))
    return out


# ---------------------------------------------------------------------------- reads


def runs(ctl: WebController) -> dict[str, Any]:
    return {"items": review.runs(ctl.rt.root)}


def open_run(ctl: WebController, report: str, which: str, offset: int, limit: int) -> dict[str, Any]:
    try:
        return review.view(ctl.rt.root, report, which, offset, limit)
    except (ReconcileError, review.ReviewError) as e:
        raise ValueError(str(e)) from None


def page(ctl: WebController, report: str, name: str, offset: int, limit: int) -> dict[str, Any]:
    """One page of one list of a saved report (rein.tools.reconcile.page)."""
    try:
        got = store.page(ctl.rt.root, report, name, offset, limit)
    except ReconcileError as e:
        raise ValueError(str(e)) from None
    if got is None:
        raise ValueError(f"{report} is not a reconciliation report of this project")
    return got


def prompt_context(ctl: WebController, raw: Any) -> tuple[str, str] | None:
    """The workspace's selection, as the text the model gets with a prompt and the label shown with it.
    ``raw`` is what the page sent: {kind: "reconciliation", report, rows: [{side, key}]}; the text itself is
    built from the saved report (``reconcile_review.context_text``), never taken from the page."""
    if raw is None:
        return None
    if (
        not isinstance(raw, dict)
        or raw.get("kind") != "reconciliation"
        or not isinstance(raw.get("report"), str)
    ):
        raise ValueError("context is {kind: reconciliation, report, rows}")
    if not ctl.rt.pack or ctl.rt.pack.spec.workspace != "reconciliation":
        raise ValueError("this project has no reconciliation workspace")
    try:
        return review.context_text(ctl.rt.root, raw["report"][:1000], _rows(raw.get("rows") or []))
    except (ReconcileError, review.ReviewError) as e:
        raise ValueError(str(e)) from None


# ---------------------------------------------------------------------------- a person's decisions


def resolve(ctl: WebController, report: str, left: list[str], right: list[str], note: str) -> dict[str, Any]:
    """You match rows a reconciliation left open (rein.tools.reconcile.resolve)."""
    note = _redacted(ctl, note)
    try:
        with review.write_lock:
            review.ensure_open(ctl.rt.root, report)
            shown, record = store.resolve(ctl.rt.root, report, left, right, note)
    except (ReconcileError, review.ReviewError) as e:
        raise ValueError(str(e)) from None
    rows = f"{record['left_rows']} = {record['right_rows']}"
    summary = f"{record['amount']} {record['currency']}: {record['note'][:120]}".strip()
    _audit(ctl, f"manual match {rows}", record, "matched by hand in the web UI", summary)
    return {"display": shown, "decision": record}


def revoke(ctl: WebController, report: str, decision_id: str) -> dict[str, Any]:
    """You undo a match made by hand."""
    try:
        with review.write_lock:
            review.ensure_open(ctl.rt.root, report)
            shown, record = store.revoke(ctl.rt.root, report, decision_id)
    except (ReconcileError, review.ReviewError) as e:
        raise ValueError(str(e)) from None
    _audit(
        ctl,
        f"undo manual match {decision_id}",
        record,
        "undone by hand in the web UI",
        f"match {decision_id} undone",
    )
    return {"display": shown, "decision": record}


def dispose(ctl: WebController, report: str, raw_rows: Any, disposition: Any, note: str) -> dict[str, Any]:
    """You say what open rows are (a timing difference, ...) or clear that (``disposition`` null)."""
    if disposition is not None and not isinstance(disposition, str):
        raise ValueError("disposition is a name or null")
    rows = _rows(raw_rows)
    try:
        out = review.dispose(ctl.rt.root, report, rows, disposition, _redacted(ctl, note))
    except (ReconcileError, review.ReviewError) as e:
        raise ValueError(str(e)) from None
    what = disposition or "cleared"
    _audit(
        ctl,
        f"disposition {what} for rows {out['rows']}",
        {"report": report, **out},
        "decided in the reconciliation workspace",
        f"{out['count']} rows: {what}",
    )
    return out


def sign_off(ctl: WebController, report: str, note: str) -> dict[str, Any]:
    try:
        record = review.sign_off(ctl.rt.root, report, _redacted(ctl, note))
    except (ReconcileError, review.ReviewError) as e:
        raise ValueError(str(e)) from None
    _audit(
        ctl,
        f"sign off {record['report']}",
        record,
        "signed off in the reconciliation workspace",
        "signed off",
    )
    return record


def reopen(ctl: WebController, report: str, note: str) -> dict[str, Any]:
    try:
        record = review.reopen(ctl.rt.root, report, _redacted(ctl, note))
    except (ReconcileError, review.ReviewError) as e:
        raise ValueError(str(e)) from None
    _audit(
        ctl,
        f"reopen {record['report']}",
        record,
        "reopened in the reconciliation workspace",
        record["note"][:120],
    )
    return record


def export(ctl: WebController, report: str) -> dict[str, Any]:
    try:
        path = review.workpaper(ctl.rt.root, report)
    except (ReconcileError, review.ReviewError) as e:
        raise ValueError(str(e)) from None
    return {"path": path.relative_to(ctl.rt.root.resolve()).as_posix()}
