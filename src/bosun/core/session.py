"""Sessions: an append-only transcript plus a small mutable state dict.

The transcript keeps everything (for audit, export and resume). After a
compaction, ``state["active_from"]`` moves forward so the API window starts at
the compaction/summary message; earlier rows stay on disk untouched.

The system prompt is frozen per session and persisted, so a resumed session
replays a byte-identical prefix (prompt cache hits, valid thinking blocks).
"""

from __future__ import annotations

import builtins
import json
import os
import secrets
import socket
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from bosun.core.messages import Block, Message, assistant_text, blocks
from bosun.llm.base import TokenUsage
from bosun.storage.db import Database


class SessionNotFound(LookupError):
    """No session matches the given id, prefix or suffix (or there is none yet)."""


class SessionConflict(RuntimeError):
    """Another bosun process changed this session since it was loaded here."""


class SessionBusy(SessionConflict):
    """Another bosun process is running a turn in this session right now."""


LEASE_TTL_S = 90.0  # a holder renews every LEASE_TTL_S / 3; a crashed holder's lease lapses after this


def _owner_alive(owner: str) -> bool:
    """False only when the owner is provably gone: a process of this machine that no longer exists."""
    host, _, rest = owner.partition("|")
    pid_text = rest.partition("|")[0]
    if host != socket.gethostname() or not pid_text.isdigit() or os.name == "nt":
        return True  # (Windows: os.kill would terminate the process; rely on the lease expiring)
    try:
        os.kill(int(pid_text), 0)
    except ProcessLookupError:
        return False
    except OSError:  # EPERM: it exists, run by someone else
        return True
    return True


def new_session_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


@dataclass
class Session:
    id: str
    project: str
    model: str
    created_at: float
    title: str | None = None
    parent_id: str | None = None
    messages: builtins.list[Message] = field(default_factory=list)
    kinds: builtins.list[str] = field(default_factory=list)
    system: list[Block] | None = None
    tools_json: str | None = None
    state: dict[str, Any] = field(default_factory=dict)
    state_version: int = 0  # the stored version this copy of the state was read at (or last wrote)

    @property
    def active_from(self) -> int:
        return int(self.state.get("active_from", 0))

    def window(self) -> builtins.list[Message]:
        return self.messages[self.active_from :]

    def totals(self) -> TokenUsage:
        t = self.state.get("totals") or {}
        return TokenUsage(
            input_tokens=t.get("input", 0),
            output_tokens=t.get("output", 0),
            cache_read=t.get("cache_read", 0),
            cache_write_5m=t.get("cache_write", 0),
            cost_usd=t.get("cost", 0.0),
        )

    def add_usage(self, u: TokenUsage) -> None:
        t = self.state.setdefault("totals", {})
        t["input"] = t.get("input", 0) + u.input_tokens
        t["output"] = t.get("output", 0) + u.output_tokens
        t["cache_read"] = t.get("cache_read", 0) + u.cache_read
        t["cache_write"] = t.get("cache_write", 0) + u.cache_write
        t["cost"] = round(t.get("cost", 0.0) + u.cost_usd, 6)


class SessionStore:
    """Persists sessions to SQLite; ``db=None`` gives an in-memory store."""

    def __init__(self, db: Database | None) -> None:
        self.db = db
        # Identifies this store (this process) as a lease holder: host, pid and a random token.
        self.owner = f"{socket.gethostname()}|{os.getpid()}|{secrets.token_hex(6)}"

    # ---------------------------------------------------------------- the turn lease

    def acquire(self, s: Session) -> None:
        """Take the session's lease for one agent turn.

        Raises :class:`SessionBusy` while another live process holds it, and :class:`SessionConflict`
        when the stored session moved on since this copy was loaded (then nothing here may run on it).
        """
        if not self.db:
            return
        now = time.time()
        with self.db.tx() as c:
            row = c.execute(
                "SELECT lease_owner, lease_until, state_version,"
                " (SELECT COALESCE(MAX(seq), -1) FROM messages WHERE session_id=?) AS last"
                " FROM sessions WHERE id=?",
                (s.id, s.id),
            ).fetchone()
            if row is None:
                return  # (a session that was never stored: nothing to coordinate)
            owner, until = row["lease_owner"], row["lease_until"]
            if owner and owner != self.owner and (until or 0) > now and _owner_alive(owner):
                raise SessionBusy(
                    f"Session {s.id} is in use by another bosun process (a turn is running there). "
                    "Wait for it to finish, or start a new session."
                )
            if row["last"] != len(s.messages) - 1 or row["state_version"] != s.state_version:
                raise SessionConflict(
                    f"Session {s.id} was continued in another bosun process since it was opened here. "
                    "Resume it again (bosun -r) to see the latest state."
                )
            c.execute(
                "UPDATE sessions SET lease_owner=?, lease_until=? WHERE id=?",
                (self.owner, now + LEASE_TTL_S, s.id),
            )

    def renew(self, s: Session) -> bool:
        """Extend a lease this store holds; False when it was lost (lapsed and taken over)."""
        if not self.db:
            return True
        cur = self.db.execute(
            "UPDATE sessions SET lease_until=? WHERE id=? AND lease_owner=?",
            (time.time() + LEASE_TTL_S, s.id, self.owner),
        )
        return cur.rowcount > 0

    def release(self, s: Session) -> None:
        if self.db:
            self.db.execute(
                "UPDATE sessions SET lease_owner=NULL, lease_until=NULL WHERE id=? AND lease_owner=?",
                (s.id, self.owner),
            )

    def create(
        self, project: str, model: str, *, parent_id: str | None = None, title: str | None = None
    ) -> Session:
        s = Session(
            id=new_session_id(),
            project=project,
            model=model,
            created_at=time.time(),
            parent_id=parent_id,
            title=title,
        )
        if self.db:
            for attempt in range(8):
                try:
                    self.db.execute(
                        "INSERT INTO sessions(id, project, title, model, parent_id, created_at, updated_at,"
                        " state_json) VALUES (?,?,?,?,?,?,?,?)",
                        (s.id, project, title, model, parent_id, s.created_at, s.created_at, "{}"),
                    )
                    break
                except sqlite3.IntegrityError:
                    # Same second, same random suffix (parallel sub-agents): draw another id.
                    if attempt == 7:
                        raise
                    s.id = new_session_id()
        return s

    def append(self, s: Session, msg: Message, kind: str = "message") -> None:
        s.messages.append(msg)
        s.kinds.append(kind)
        if s.title is None and msg.get("role") == "user" and kind == "message":
            title = _title_from(msg)
            if title:
                s.title = title
                if self.db:
                    self.db.execute("UPDATE sessions SET title=? WHERE id=?", (title, s.id))
        if self.db:
            now = time.time()
            seq = len(s.messages) - 1
            try:
                with self.db.tx() as c:
                    # Optimistic check: the transcript in the database must end where ours did. Two
                    # processes resuming one session would otherwise interleave (or collide on seq).
                    last = c.execute(
                        "SELECT COALESCE(MAX(seq), -1) FROM messages WHERE session_id=?", (s.id,)
                    ).fetchone()[0]
                    if last != seq - 1:
                        raise SessionConflict(s.id)
                    # and no other live process may be in the middle of a turn
                    lease = c.execute(
                        "SELECT lease_owner, lease_until FROM sessions WHERE id=?", (s.id,)
                    ).fetchone()
                    if (
                        lease is not None
                        and lease["lease_owner"]
                        and lease["lease_owner"] != self.owner
                        and (lease["lease_until"] or 0) > now
                        and _owner_alive(lease["lease_owner"])
                    ):
                        raise SessionConflict(s.id)
                    c.execute(
                        "INSERT INTO messages(session_id, seq, role, kind, content_json, created_at)"
                        " VALUES (?,?,?,?,?,?)",
                        (s.id, seq, msg["role"], kind, json.dumps(msg, ensure_ascii=False), now),
                    )
                    c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, s.id))
            except (SessionConflict, sqlite3.IntegrityError):
                s.messages.pop()
                s.kinds.pop()
                raise SessionConflict(
                    f"Session {s.id} was continued in another bosun process since it was opened here; "
                    "this process stopped writing to it. Resume it again (bosun -r) to see the latest state."
                ) from None

    def save_state(self, s: Session) -> None:
        """Write the session's state, compare-and-swap on its version: a copy that is behind what is
        stored (another process saved since) raises :class:`SessionConflict` instead of overwriting."""
        if not self.db:
            return
        cur = self.db.execute(
            "UPDATE sessions SET state_json=?, model=?, updated_at=?, state_version=state_version+1"
            " WHERE id=? AND state_version=?",
            (json.dumps(s.state, ensure_ascii=False), s.model, time.time(), s.id, s.state_version),
        )
        if cur.rowcount > 0:
            s.state_version += 1
        elif self.db.one("SELECT 1 AS x FROM sessions WHERE id=?", (s.id,)) is not None:
            raise SessionConflict(
                f"Session {s.id} was saved by another bosun process since it was opened here; "
                "not overwriting its newer state. Resume it again (bosun -r) to see it."
            )

    def freeze_prompt(self, s: Session, system: list[Block], tools: builtins.list[dict[str, Any]]) -> None:
        s.system = system
        s.tools_json = json.dumps(tools, sort_keys=True, ensure_ascii=False)
        if self.db:
            self.db.execute(
                "UPDATE sessions SET system_json=?, tools_json=? WHERE id=?",
                (json.dumps(system, ensure_ascii=False), s.tools_json, s.id),
            )

    def load(self, session_id: str) -> Session:
        if not self.db:
            raise SessionNotFound(session_id)
        row = self.db.one("SELECT * FROM sessions WHERE id=?", (session_id,))
        if row is None:
            raise SessionNotFound(f"no session matches {session_id!r}")
        s = Session(
            id=row["id"],
            project=row["project"],
            model=row["model"],
            created_at=row["created_at"],
            title=row["title"],
            parent_id=row["parent_id"],
            system=json.loads(row["system_json"]) if row["system_json"] else None,
            tools_json=row["tools_json"],
            state=json.loads(row["state_json"] or "{}"),
            state_version=int(row["state_version"] or 0),
        )
        for m in self.db.query(
            "SELECT kind, content_json FROM messages WHERE session_id=? ORDER BY seq", (s.id,)
        ):
            s.messages.append(json.loads(m["content_json"]))
            s.kinds.append(m["kind"])
        return s

    def resolve(self, prefix: str, project: str | None = None) -> str | None:
        """Accept a full id, a unique prefix, or a unique suffix (the random tail)."""
        if not self.db:
            return None
        esc = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")  # literal match
        rows = self.db.query(
            "SELECT id FROM sessions WHERE (id LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\') AND parent_id IS NULL"
            + (" AND project=?" if project else "")
            + " ORDER BY updated_at DESC LIMIT 2",
            (esc + "%", "%" + esc, *([project] if project else [])),
        )
        return rows[0]["id"] if len(rows) == 1 else None

    def latest(self, project: str) -> str | None:
        if not self.db:
            return None
        row = self.db.one(
            "SELECT id FROM sessions s WHERE project=? AND parent_id IS NULL"
            " AND EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id)"  # skip never-used sessions
            " ORDER BY updated_at DESC LIMIT 1",
            (project,),
        )
        return row["id"] if row else None

    def list(self, project: str | None = None, limit: int = 20) -> builtins.list[dict[str, Any]]:
        if not self.db:
            return []
        q = (
            "SELECT s.id, s.title, s.model, s.updated_at, s.state_json,"
            " (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS n"
            " FROM sessions s WHERE s.parent_id IS NULL"
            " AND EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id)"
        )
        params: list[Any] = []
        if project:
            q += " AND s.project=?"
            params.append(project)
        q += " ORDER BY s.updated_at DESC LIMIT ?"
        params.append(limit)
        out = []
        for r in self.db.query(q, params):
            st = json.loads(r["state_json"] or "{}")
            out.append(
                {
                    "id": r["id"],
                    "title": r["title"] or "(untitled)",
                    "model": r["model"],
                    "updated_at": r["updated_at"],
                    "messages": r["n"],
                    "cost": (st.get("totals") or {}).get("cost", 0.0),
                }
            )
        return out

    def log_usage(
        self,
        session_id: str,
        *,
        model: str,
        purpose: str,
        usage: TokenUsage,
        stop_reason: str | None,
        request_id: str | None,
        latency_s: float,
    ) -> None:
        if self.db:
            self.db.execute(
                "INSERT INTO usage_log(session_id, ts, model, purpose, input_tokens, output_tokens, cache_read,"
                " cache_write, cost_usd, stop_reason, request_id, latency_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session_id,
                    time.time(),
                    model,
                    purpose,
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.cache_read,
                    usage.cache_write,
                    usage.cost_usd,
                    stop_reason,
                    request_id,
                    int(latency_s * 1000),
                ),
            )

    def usage_breakdown(self, session_id: str) -> builtins.list[dict[str, Any]]:
        if not self.db:
            return []
        rows = self.db.query(
            "SELECT model, purpose, COUNT(*) AS calls, SUM(input_tokens) AS input, SUM(output_tokens) AS output,"
            " SUM(cache_read) AS cache_read, SUM(cache_write) AS cache_write, SUM(cost_usd) AS cost,"
            " AVG(latency_ms) AS latency FROM usage_log WHERE session_id=? OR session_id IN"
            " (SELECT id FROM sessions WHERE parent_id=?) GROUP BY model, purpose ORDER BY cost DESC",
            (session_id, session_id),
        )
        return [dict(r) for r in rows]


def _title_from(msg: Message) -> str | None:
    for b in blocks(msg):
        if b.get("type") == "text":
            t = b["text"].strip()
            if t.startswith("<"):  # skip injected context blocks (memories, reminders)
                continue
            line = t.splitlines()[0] if t else ""
            return (line[:70] + "…") if len(line) > 70 else line or None
    return None


def transcript_markdown(s: Session) -> str:
    """Human-readable export of the full transcript."""
    out = [f"# {s.title or 'Session'}\n", f"*Session `{s.id}` · model `{s.model}`*\n"]
    for m, kind in zip(s.messages, s.kinds, strict=False):
        role = m.get("role")
        if kind in ("compaction", "summary"):
            out.append("\n---\n*Context compacted.*\n")
            continue
        if role == "system":
            continue
        for b in blocks(m):
            t = b.get("type")
            if t == "text" and not b["text"].startswith("<"):
                out.append(f"\n**{'You' if role == 'user' else 'Bosun'}:** {b['text']}\n")
            elif t == "tool_use":
                out.append(
                    f"\n> ⏺ `{b['name']}` `{json.dumps(b.get('input', {}), ensure_ascii=False)[:300]}`\n"
                )
            elif t == "tool_result":
                c = b.get("content")
                text = c if isinstance(c, str) else assistant_text(c or [])
                out.append("\n```text\n" + (text[:1500] + ("\n…" if len(text) > 1500 else "")) + "\n```\n")
    return "".join(out)
