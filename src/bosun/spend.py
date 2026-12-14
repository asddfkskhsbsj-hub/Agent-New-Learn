"""Spend ceilings (``[spend]``): stop sending requests once model calls have cost a set amount.

Costs come from ``usage_log``, where every model call is recorded with its price (bosun.models), so a
ceiling sees the main agent, its sub-agents and background work alike. Three scopes:

* ``session_usd``: one conversation and its sub-agents;
* ``daily_usd``: every session in bosun's state database since local midnight (all projects and all bosun
  processes on this machine that share ``~/.bosun``);
* ``monthly_usd``: the same, since the first of the month.

The agent checks before each model call (``Agent._loop``), so reaching a ceiling ends the turn cleanly,
like ``context.max_turns``; the router's guard checks the daily and monthly ceilings for every other request
(titles, memory extraction, compaction). A check comes before the call it allows, so the last call can go
past a ceiling by its own cost, and sub-agents running at once each by one call (``subagent.max_parallel``). Calls to a model with no known price cost $0 here: a ceiling can't count
them, and bosun says so at startup.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from bosun.llm.base import ProviderError

if TYPE_CHECKING:
    from bosun.config import Settings
    from bosun.core.session import Session
    from bosun.storage.db import Database

Scope = Literal["session", "day", "month"]
SCOPES: tuple[Scope, ...] = ("session", "day", "month")
KEYS: dict[Scope, str] = {"session": "session_usd", "day": "daily_usd", "month": "monthly_usd"}
LABELS: dict[Scope, str] = {"session": "for this session", "day": "today", "month": "this month"}
WARN_AT = 0.8  # a notice when a scope first passes this share of its ceiling


@dataclass(frozen=True, slots=True)
class Verdict:
    stop: str | None = None  # why nothing more may be sent
    warning: str | None = None  # a ceiling is near (said once per scope and period)


class SpendCeiling:
    """Reads the ceilings from ``settings.spend`` on every check, so a change (``/spend``) applies at once."""

    def __init__(self, settings: Settings, db: Database, *, clock: Callable[[], float] = time.time) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self._warned: set[tuple[str, str]] = set()

    def limit(self, scope: Scope) -> float | None:
        value: float | None = getattr(self.settings.spend, KEYS[scope])
        return value

    @property
    def active(self) -> bool:
        return any(self.limit(s) is not None for s in SCOPES)

    def spent(self, scope: Scope, session: Session | None = None) -> float:
        """Dollars spent in ``scope`` (``session``: the conversation ``session`` belongs to)."""
        if scope == "session":
            if session is None:
                return 0.0
            root = session.parent_id or session.id
            rows = self.db.query(
                "SELECT COALESCE(SUM(cost_usd), 0) AS c FROM usage_log WHERE session_id = ?"
                " OR session_id IN (SELECT id FROM sessions WHERE parent_id = ?)",
                (root, root),
            )
        else:
            rows = self.db.query(
                "SELECT COALESCE(SUM(cost_usd), 0) AS c FROM usage_log WHERE ts >= ?", (self.since(scope),)
            )
        return float(rows[0]["c"]) if rows else 0.0

    def since(self, scope: Scope) -> float:
        """When the current day or month began, in local time (epoch seconds)."""
        t = time.localtime(self.clock())
        day = 1 if scope == "month" else t.tm_mday
        return time.mktime((t.tm_year, t.tm_mon, day, 0, 0, 0, 0, 0, -1))

    def check(self, session: Session | None, scopes: tuple[Scope, ...] = SCOPES) -> Verdict:
        warning = None
        for scope in scopes:
            limit = self.limit(scope)
            if limit is None or (scope == "session" and session is None):
                continue
            spent = self.spent(scope, session)
            if spent >= limit:
                return Verdict(stop=self.stop_text(scope, spent, limit))
            period = (
                (session.parent_id or session.id) if scope == "session" and session else self._period(scope)
            )
            if spent >= WARN_AT * limit and (scope, period) not in self._warned and warning is None:
                self._warned.add((scope, period))
                warning = f"${spent:.2f} of the ${limit:.2f} spend ceiling {LABELS[scope]} used."
        return Verdict(warning=warning)

    def guard(self, model: str) -> None:
        """The router's check of every request: the daily and monthly ceilings (it knows no session)."""
        verdict = self.check(None, ("day", "month"))
        if verdict.stop:
            raise ProviderError(verdict.stop)

    def stop_text(self, scope: Scope, spent: float, limit: float) -> str:
        return (
            f"Spend ceiling reached: ${spent:.2f} of ${limit:.2f} {LABELS[scope]}, so nothing more is sent "
            f"to the model. Raise it with /spend in the terminal, or spend.{KEYS[scope]} in ~/.bosun/config.toml."
        )

    def summary(self, session: Session | None) -> list[tuple[Scope, float, float | None]]:
        """(scope, spent, ceiling) for each scope."""
        return [(s, self.spent(s, session), self.limit(s)) for s in SCOPES]

    def _period(self, scope: Scope) -> str:
        return time.strftime("%Y-%m" if scope == "month" else "%Y-%m-%d", time.localtime(self.clock()))
