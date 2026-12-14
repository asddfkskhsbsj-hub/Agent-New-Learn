"""Spend ceilings (bosun.spend): what counts, when a turn stops, and where they can be set."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from bosun.config import ConfigError, Settings, load_settings
from bosun.core.events import Notice, TurnEnded
from bosun.llm.base import ModelRequest, ProviderError, StreamEvent, TokenUsage
from bosun.llm.fake import FakeProvider
from bosun.spend import SpendCeiling
from bosun.storage.db import Database

from .conftest import collect, write_config


class Priced(FakeProvider):
    """The scripted provider, charging ``price`` dollars a call."""

    price: float = 0.0

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        async for ev in super().stream(request):
            if ev.kind == "done" and ev.response is not None:
                ev.response.usage.cost_usd = self.price
            yield ev


def _priced(script: list[Any], price: float) -> Priced:
    p = Priced.from_steps(script)
    p.price = price
    return p


def _log(rt: Any, session_id: str, cost: float, ts: float | None = None) -> None:
    rt.store.log_usage(
        session_id,
        model="m",
        purpose="main",
        usage=TokenUsage(cost_usd=cost),
        stop_reason="end_turn",
        request_id=None,
        latency_s=0.1,
    )
    if ts is not None:
        rt.db.execute("UPDATE usage_log SET ts = ? WHERE id = (SELECT MAX(id) FROM usage_log)", (ts,))


# ------------------------------------------------------------------------------------------ configuration


def test_a_project_may_lower_a_ceiling_but_not_raise_it(tmp_path: Path, bosun_home: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (bosun_home / "config.toml").write_text("[spend]\nsession_usd = 5\ndaily_usd = 20\n")
    write_config(root, "[spend]\nsession_usd = 50\ndaily_usd = 2\nmonthly_usd = 100\n")
    s = load_settings(root)
    assert (s.spend.session_usd, s.spend.daily_usd, s.spend.monthly_usd) == (5, 2, 100)
    # your command line is yours: it sets the session's ceiling outright
    assert load_settings(root, {"spend": {"session_usd": 9}}).spend.session_usd == 9
    with pytest.raises(ConfigError):
        load_settings(root, {"spend": {"daily_usd": 0}})


def test_cli_max_cost_sets_the_session_ceiling() -> None:
    from bosun.cli import _overrides, _parser

    assert _overrides(_parser().parse_args(["--max-cost", "2.5"]))["spend"] == {"session_usd": 2.5}


# ------------------------------------------------------------------------------------------ accounting


async def test_session_spend_counts_its_sub_agents(make_runtime: Any) -> None:
    rt = await make_runtime()
    lead = rt.new_session()
    child = rt.store.create(str(rt.root), "m", parent_id=lead.id, title="sub-agent")
    other = rt.new_session()
    _log(rt, lead.id, 1.0)
    _log(rt, child.id, 0.25)
    _log(rt, other.id, 7.0)
    assert rt.spend.spent("session", lead) == pytest.approx(1.25)
    assert rt.spend.spent("session", child) == pytest.approx(1.25)  # a sub-agent spends its parent's budget
    assert rt.spend.spent("day") == pytest.approx(8.25)


def test_day_and_month_start_at_local_midnight(tmp_path: Path) -> None:
    db = Database(":memory:")
    noon = time.mktime((2026, 12, 13, 12, 0, 0, 0, 0, -1))
    ceiling = SpendCeiling(Settings(), db, clock=lambda: noon)
    rows = [
        (time.mktime((2026, 12, 13, 0, 0, 1, 0, 0, -1)), 1.0),  # today
        (time.mktime((2026, 12, 12, 23, 59, 0, 0, 0, -1)), 2.0),  # yesterday, this month
        (time.mktime((2026, 11, 30, 23, 0, 0, 0, 0, -1)), 4.0),  # last month
    ]
    for ts, cost in rows:
        db.execute("INSERT INTO usage_log(session_id, ts, cost_usd) VALUES ('s', ?, ?)", (ts, cost))
    assert ceiling.spent("day") == 1.0 and ceiling.spent("month") == 3.0


async def test_warns_once_near_a_ceiling_and_stops_at_it(make_runtime: Any) -> None:
    rt = await make_runtime(overrides={"spend": {"daily_usd": 10}})
    s = rt.new_session()
    _log(rt, s.id, 8.5)
    first = rt.spend.check(s)
    assert first.stop is None and first.warning and "$8.50 of the $10.00" in first.warning
    assert rt.spend.check(s).warning is None  # said once
    _log(rt, s.id, 1.5)
    stop = rt.spend.check(s).stop
    assert stop and "$10.00 of $10.00 today" in stop and "daily_usd" in stop


# ------------------------------------------------------------------------------------------ enforcement


async def test_a_turn_stops_before_the_call_that_would_go_over(make_runtime: Any) -> None:
    script = [
        {"tools": [{"name": "glob", "input": {"pattern": "*"}}]},
        {"tools": [{"name": "glob", "input": {"pattern": "*.md"}}]},
        {"text": "never sent"},
    ]
    provider = _priced(script, 0.3)
    rt = await make_runtime(provider=provider, overrides={"spend": {"session_usd": 0.5}})
    session = rt.new_session()
    events = await collect(rt.agent_for(session).run("look around"))
    ended = next(e for e in events if isinstance(e, TurnEnded))
    assert ended.stop_reason == "spend_limit"
    assert len(provider.requests) == 2  # $0.30, then $0.60: the third call is never made
    notes = [e.text for e in events if isinstance(e, Notice)]
    assert any("Spend ceiling reached: $0.60 of $0.50 for this session" in n for n in notes)
    # every tool call still has its result: the transcript stays valid for the next turn
    last = session.messages[-1]
    assert last["role"] == "user" and all(b["type"] == "tool_result" for b in last["content"])
    # raising the ceiling (what /spend does) lets the conversation go on
    rt.settings.spend.session_usd = 5.0
    events = await collect(rt.agent_for(session).run("go on"))
    assert next(e for e in events if isinstance(e, TurnEnded)).stop_reason == "end_turn"


async def test_a_sub_agent_stops_at_its_conversations_session_ceiling(make_runtime: Any) -> None:
    script = [
        {"tools": [{"name": "glob", "input": {"pattern": "*"}}]},
        {"text": "never sent"},
    ]
    provider = _priced(script, 0.1)
    rt = await make_runtime(provider=provider, overrides={"spend": {"session_usd": 0.5}})
    lead = rt.new_session()
    _log(rt, lead.id, 0.45)  # the lead agent has spent most of the conversation's budget
    events = await collect(rt._build_subagent(lead).run("look around"))
    ended = next(e for e in events if isinstance(e, TurnEnded))
    assert ended.stop_reason == "spend_limit"
    assert len(provider.requests) == 1  # $0.45 + $0.10: the sub-agent's second call is never made
    assert rt.spend.spent("session", lead) == pytest.approx(0.55)  # and its cost counts for the conversation
    # A conversation already at its ceiling sends nothing more, through a sub-agent either
    provider = _priced(script, 0.1)
    rt = await make_runtime(provider=provider, overrides={"spend": {"session_usd": 0.5}})
    lead = rt.new_session()
    _log(rt, lead.id, 0.5)
    events = await collect(rt._build_subagent(lead).run("look around"))
    assert next(e for e in events if isinstance(e, TurnEnded)).stop_reason == "spend_limit"
    assert provider.requests == []


async def test_a_new_session_starts_fresh_but_the_day_is_shared(make_runtime: Any) -> None:
    rt = await make_runtime(
        provider=FakeProvider.from_steps([{"text": "hi"}] * 2),
        overrides={"spend": {"session_usd": 1, "daily_usd": 3}},
    )
    spent = rt.new_session()
    _log(rt, spent.id, 1.0)
    events = await collect(rt.agent_for(spent).run("again"))
    assert next(e for e in events if isinstance(e, TurnEnded)).stop_reason == "spend_limit"
    fresh = rt.new_session()
    events = await collect(rt.agent_for(fresh).run("hello"))
    assert next(e for e in events if isinstance(e, TurnEnded)).stop_reason == "end_turn"
    _log(rt, fresh.id, 2.5)  # the day's ceiling now holds for every session
    events = await collect(rt.agent_for(rt.new_session()).run("hello"))
    assert next(e for e in events if isinstance(e, TurnEnded)).stop_reason == "spend_limit"


async def test_the_router_refuses_background_requests_past_the_day(project: Path, bosun_home: Path) -> None:
    from bosun.llm.router import ProviderRouter
    from bosun.runtime import Runtime

    (bosun_home / "config.toml").write_text("[spend]\ndaily_usd = 1\n")
    rt = await Runtime.create(cwd=project, persist=False, start_mcp=False)  # the real router
    try:
        assert isinstance(rt.provider, ProviderRouter) and rt.provider.guard is not None
        rt.provider.guard("claude-haiku-5-5")  # under the ceiling: allowed
        _log(rt, rt.new_session().id, 1.2)
        with pytest.raises(ProviderError, match="Spend ceiling reached"):
            rt.provider.guard("claude-haiku-5-5")  # a title, a memory extraction: refused too
    finally:
        await rt.aclose()
        rt.db.close()


async def test_an_unpriced_model_is_called_out(make_runtime: Any) -> None:
    rt = await make_runtime(overrides={"spend": {"session_usd": 1}, "model": {"name": "ollama/llama3"}})
    assert any("can't count its calls" in n for n in rt.startup_notes())
    plain = await make_runtime(overrides={"model": {"name": "ollama/llama3"}})
    assert not any("can't count" in n for n in plain.startup_notes())


# ------------------------------------------------------------------------------------------ frontends


async def test_spend_command_shows_and_sets_ceilings(make_runtime: Any) -> None:
    from bosun.ui.commands import cmd_spend

    rt = await make_runtime(overrides={"spend": {"session_usd": 2}})
    session = rt.new_session()
    console = Console(record=True, width=120)
    app = SimpleNamespace(rt=rt, session=session, console=console)
    await cmd_spend(app, "")  # type: ignore[arg-type]
    shown = console.export_text()
    assert "of $2.00" in shown and "no ceiling" in shown
    await cmd_spend(app, "day 7.5")  # type: ignore[arg-type]
    assert rt.settings.spend.daily_usd == 7.5 and "today: $7.50" in console.export_text()
    await cmd_spend(app, "off")  # type: ignore[arg-type]
    assert rt.settings.spend.session_usd is None
    await cmd_spend(app, "day -3")  # type: ignore[arg-type]
    assert rt.settings.spend.daily_usd == 7.5 and "Usage: /spend" in console.export_text()


async def test_web_usage_reports_the_ceilings(make_runtime: Any) -> None:
    from bosun.web import panels

    rt = await make_runtime(overrides={"spend": {"monthly_usd": 40}})
    session = rt.new_session()
    out = panels.usage(SimpleNamespace(rt=rt, session=session), days=7)  # type: ignore[arg-type]
    month = next(c for c in out["ceilings"] if c["scope"] == "month")
    assert month == {"scope": "month", "spent": 0.0, "limit": 40}
