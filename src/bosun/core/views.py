"""The structured views (``ToolResult.display``) of a session's tool calls, kept for replay.

The executor stores each call's display after redaction, exactly as the live event carried it; the web UI's
replay of a reloaded chat reads it back, so a check's result, a diff or a reconciliation looks the same
live and later, without being rebuilt from the text the model got.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from bosun.storage.db import Database

log = logging.getLogger(__name__)

MAX_VIEW = 1 << 20  # a larger view isn't kept (the replay then shows the result's text)


class ToolViews:
    def __init__(self, db: Database) -> None:
        self.db = db

    def save(self, session_id: str, call_id: str, display: dict[str, Any]) -> None:
        text = json.dumps(display, ensure_ascii=False, default=str)
        if len(text) > MAX_VIEW:
            log.info("not keeping the %d-character view of %s", len(text), call_id)
            return
        self.db.execute(
            "INSERT OR REPLACE INTO tool_views(session_id, call_id, display_json, created_at) VALUES (?,?,?,?)",
            (session_id, call_id, text, time.time()),
        )

    def for_session(self, session_id: str) -> dict[str, dict[str, Any]]:
        out = {}
        for r in self.db.query(
            "SELECT call_id, display_json FROM tool_views WHERE session_id=?", (session_id,)
        ):
            try:
                out[r["call_id"]] = json.loads(r["display_json"])
            except ValueError:
                log.warning("unreadable view of %s skipped", r["call_id"])
        return out
