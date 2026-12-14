"""SQLite storage with versioned migrations.

One file (``~/.bosun/state.db``) holds sessions, transcripts, usage and long-term
memory. WAL mode lets several bosun processes share it; a process-wide lock
serialises writes from worker threads. Every connection has the SQL function
``rein_fts`` (:func:`bosun.storage.fts.index_text`), which full-text indexes use.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bosun.storage.fts import index_text

MIGRATIONS: list[str] = [
    # v1
    """
    CREATE TABLE sessions (
        id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        title TEXT,
        model TEXT,
        parent_id TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        system_json TEXT,
        tools_json TEXT,
        state_json TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX sessions_project ON sessions(project, updated_at DESC);

    CREATE TABLE messages (
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        role TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'message',
        content_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (session_id, seq)
    );

    CREATE TABLE usage_log (
        id INTEGER PRIMARY KEY,
        session_id TEXT,
        ts REAL NOT NULL,
        model TEXT,
        purpose TEXT,
        input_tokens INTEGER, output_tokens INTEGER,
        cache_read INTEGER, cache_write INTEGER,
        cost_usd REAL, stop_reason TEXT, request_id TEXT, latency_ms INTEGER
    );
    CREATE INDEX usage_session ON usage_log(session_id);

    CREATE TABLE memories (
        id INTEGER PRIMARY KEY,
        scope TEXT NOT NULL,             -- 'user' | 'project'
        project TEXT,                    -- project root for project scope
        kind TEXT NOT NULL,              -- preference | fact | procedure | episode
        content TEXT NOT NULL,
        importance INTEGER NOT NULL DEFAULT 3,
        pinned INTEGER NOT NULL DEFAULT 0,
        source_session TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        last_used_at REAL,
        use_count INTEGER NOT NULL DEFAULT 0,
        embedding BLOB,
        embedding_model TEXT
    );
    CREATE INDEX memories_scope ON memories(scope, project);
    CREATE VIRTUAL TABLE memories_fts USING fts5(
        content, kind, content='memories', content_rowid='id', tokenize='porter unicode61'
    );
    CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
        INSERT INTO memories_fts(rowid, content, kind) VALUES (new.id, new.content, new.kind);
    END;
    CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
        INSERT INTO memories_fts(memories_fts, rowid, content, kind) VALUES ('delete', old.id, old.content, old.kind);
    END;
    CREATE TRIGGER memories_au AFTER UPDATE OF content, kind ON memories BEGIN
        INSERT INTO memories_fts(memories_fts, rowid, content, kind) VALUES ('delete', old.id, old.content, old.kind);
        INSERT INTO memories_fts(rowid, content, kind) VALUES (new.id, new.content, new.kind);
    END;
    """,
    # v2: one writer per session at a time (a lease held for a whole agent turn) and a version
    # number that makes state updates compare-and-swap.
    """
    ALTER TABLE sessions ADD COLUMN lease_owner TEXT;
    ALTER TABLE sessions ADD COLUMN lease_until REAL;
    ALTER TABLE sessions ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0;
    """,
    # v3: an audit trail of every tool call: what ran, how it was authorized, and its outcome.
    """
    CREATE TABLE audit_log (
        id INTEGER PRIMARY KEY,
        ts REAL NOT NULL,
        session_id TEXT,
        project TEXT,
        call_id TEXT,
        tool TEXT NOT NULL,
        label TEXT,
        input_json TEXT,
        decision TEXT NOT NULL,
        reason TEXT,
        is_error INTEGER NOT NULL DEFAULT 0,
        summary TEXT,
        seconds REAL,
        redacted TEXT
    );
    CREATE INDEX audit_session ON audit_log(session_id, ts);
    CREATE INDEX audit_project ON audit_log(project, ts);
    """,
    # v4: memories are indexed through rein_fts, so Chinese, Japanese and Korean words can be found.
    """
    DROP TRIGGER memories_ai;
    DROP TRIGGER memories_ad;
    DROP TRIGGER memories_au;
    DROP TABLE memories_fts;
    CREATE VIRTUAL TABLE memories_fts USING fts5(content, kind, tokenize='porter unicode61');
    INSERT INTO memories_fts(rowid, content, kind) SELECT id, rein_fts(content), kind FROM memories;
    CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
        INSERT INTO memories_fts(rowid, content, kind) VALUES (new.id, rein_fts(new.content), new.kind);
    END;
    CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
        DELETE FROM memories_fts WHERE rowid = old.id;
    END;
    CREATE TRIGGER memories_au AFTER UPDATE OF content, kind ON memories BEGIN
        DELETE FROM memories_fts WHERE rowid = old.id;
        INSERT INTO memories_fts(rowid, content, kind) VALUES (new.id, rein_fts(new.content), new.kind);
    END;
    """,
    # v5: user-wide memories a chat saved before packs could keep data in their project (models = "local")
    # can't show which pack wrote them, so they fail closed: each belongs to the project its chat ran in;
    # one whose chat is gone is quarantined (no scope reads it). Memories you added by hand stay user-wide.
    """
    UPDATE memories
       SET scope = 'project', project = (SELECT s.project FROM sessions s WHERE s.id = memories.source_session)
     WHERE scope = 'user' AND source_session IS NOT NULL
       AND EXISTS (SELECT 1 FROM sessions s WHERE s.id = memories.source_session);
    UPDATE memories SET scope = 'quarantine' WHERE scope = 'user' AND source_session IS NOT NULL;
    """,
    # v6: the structured view (``display``) of each tool call, as the UI showed it live, so a reloaded chat
    # shows the same without rebuilding it from the text the model got.
    """
    CREATE TABLE tool_views (
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        call_id TEXT NOT NULL,
        display_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (session_id, call_id)
    );
    """,
    # v7: spend ceilings sum the day's and the month's calls before every request (bosun.spend)
    """
    CREATE INDEX IF NOT EXISTS usage_ts ON usage_log(ts);
    """,
]


class Database:
    def __init__(self, path: Path | str, migrations: Sequence[str] = MIGRATIONS) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("rein_fts", 1, index_text, deterministic=True)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self._migrate(migrations)

    def _migrate(self, migrations: Sequence[str]) -> None:
        with self._lock:
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            for i, script in enumerate(migrations[version:], start=version + 1):
                self.conn.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in _split_sql(script):
                        self.conn.execute(stmt)
                    self.conn.execute(f"PRAGMA user_version={i}")
                    self.conn.execute("COMMIT")
                except Exception:
                    self.conn.execute("ROLLBACK")
                    raise

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def close(self) -> None:
        with self._lock:
            self.conn.close()


def _split_sql(script: str) -> list[str]:
    """Split a migration script on statement boundaries, keeping trigger bodies intact."""
    out: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        buf.append(line)
        candidate = "\n".join(buf).strip()
        if candidate.endswith(";") and sqlite3.complete_statement(candidate):
            out.append(candidate)
            buf = []
    tail = "\n".join(buf).strip()
    if tail:
        out.append(tail)
    return [s for s in out if s.strip(" ;\n")]
