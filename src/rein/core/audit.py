"""Audit trail: every tool call, how it was authorized, and how it ended.

One row per call in ``audit_log`` (state.db), written by the tool executor. ``decision`` is one of:

    allowed          ran without asking (read-only, an allow rule, the mode, or a PreToolUse hook)
    approved         the user approved it once
    approved_always  the user approved it and added a rule
    denied           refused by a deny rule or by plan mode
    denied_by_user   the user declined it
    blocked          a PreToolUse hook blocked it
    needs_approval   it needed approval and no one could give it (headless, sub-agent)
    invalid          unknown tool or invalid input; nothing ran

The input is stored after redaction and cut at 4,000 characters. Rows outlive their sessions on
purpose: deleting a chat must not delete the record of what it did.
"""

from __future__ import annotations

import json
import time
from typing import Any

from rein.storage.db import Database

DECISIONS = (
    "allowed",
    "approved",
    "approved_always",
    "denied",
    "denied_by_user",
    "blocked",
    "needs_approval",
    "invalid",
)
_MAX_INPUT = 4000


class AuditLog:
    def __init__(self, db: Database, project: str) -> None:
        self.db = db
        self.project = project

    def record(self, session_id: str, entry: dict[str, Any]) -> None:
        raw = json.dumps(entry.get("input", {}), ensure_ascii=False, default=str)
        if len(raw) > _MAX_INPUT:  # cut, but still valid JSON
            raw = json.dumps({"truncated": raw[:_MAX_INPUT]}, ensure_ascii=False)
        self.db.execute(
            "INSERT INTO audit_log(ts, session_id, project, call_id, tool, label, input_json, decision, reason,"
            " is_error, summary, seconds, redacted) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                time.time(),
                session_id,
                self.project,
                entry.get("call_id"),
                entry["tool"],
                entry.get("label"),
                raw,
                entry["decision"],
                (entry.get("reason") or None) and str(entry["reason"])[:1000],
                int(bool(entry.get("is_error"))),
                (entry.get("summary") or None) and str(entry["summary"])[:500],
                round(float(entry.get("seconds") or 0.0), 3),
                entry.get("redacted") or None,
            ),
        )

    def entries(
        self, *, session_ids: list[str] | None = None, limit: int = 200, before_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Newest first; ``session_ids`` narrows to those sessions (else: this project)."""
        where: list[str] = ["project=?"]
        params: list[Any] = [self.project]
        if session_ids is not None:
            if not session_ids:
                return []
            where.append(f"session_id IN ({','.join('?' * len(session_ids))})")
            params += session_ids
        if before_id is not None:
            where.append("id<?")
            params.append(before_id)
        rows = self.db.query(
            f"SELECT * FROM audit_log WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
            (*params, max(1, min(limit, 1000))),
        )
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["input"] = json.loads(d.pop("input_json") or "{}")
            except ValueError:
                d["input"] = {}
            d["is_error"] = bool(d["is_error"])
            out.append(d)
        return out
