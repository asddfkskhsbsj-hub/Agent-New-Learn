"""task: delegate a self-contained, read-only investigation to a sub-agent.

The sub-agent gets a fresh context window (only its brief), a research system
prompt and read-only tools; it runs under plan-mode permissions with no
approver, so anything with side effects is refused rather than prompted. Only
its final report enters the lead agent's context, which is the point: large
search results stay out of the main window.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field

from bosun.core.events import (
    Notice,
    SubagentEvent,
    SubagentStarted,
    ToolCallFinished,
    ToolCallReady,
    TurnEnded,
)
from bosun.tools.base import Tool, ToolContext, ToolResult, error

_FORWARD = (ToolCallReady, ToolCallFinished, Notice, TurnEnded)


class SubagentRunner:
    def __init__(self, factory: Callable[[Any], Any], max_parallel: int = 4) -> None:
        self.factory = factory  # (parent Session) -> Agent
        self._sem = asyncio.Semaphore(max_parallel)

    async def run(self, prompt: str, description: str, ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        async with self._sem:
            agent = self.factory(ctx.session)
            ctx.session.state.setdefault("subagents", {})[agent.session.id] = {
                "description": description,
                "call_id": ctx.tool_use_id,
            }
            ctx.emit(SubagentStarted(ctx.tool_use_id, description, agent.session.id))
            final, stats = "", {"iterations": 0, "tool_calls": 0, "cost": 0.0, "stop": "unknown"}
            try:
                async for ev in agent.run(prompt):
                    if isinstance(ev, _FORWARD):
                        ctx.emit(SubagentEvent(ctx.tool_use_id, description, ev))
                    if isinstance(ev, TurnEnded):
                        final = ev.text
                        stats = {
                            "iterations": ev.iterations,
                            "tool_calls": ev.tool_calls,
                            "cost": ev.cost_usd,
                            "stop": ev.stop_reason,
                        }
            finally:
                ctx.session.add_usage(agent.session.totals())
            return final, stats


class TaskInput(BaseModel):
    description: str = Field(description="3-6 word summary of the task, shown to the user.")
    prompt: str = Field(
        description="Complete, self-contained brief: the question, relevant context, where to look, "
        "and what the report must contain. The sub-agent cannot see this conversation."
    )


class Task(Tool):
    name = "task"
    description = (
        "Launch a research sub-agent with its own context window and read-only tools (file search/read, grep, "
        "read-only shell commands, knowledge base, SQL reads, web). Use it for broad investigations whose "
        "intermediate results you don't need in this conversation, e.g. mapping how a subsystem works or "
        "surveying many files. Launch several in one response to run them in parallel. It returns a report."
    )
    Input = TaskInput
    read_only = True  # the sub-agent itself is read-only

    def label(self, args: TaskInput) -> str:
        return f"task({args.description})"

    async def run(self, args: TaskInput, ctx: ToolContext) -> ToolResult:
        runner: SubagentRunner | None = ctx.services.subagents
        if runner is None or ctx.depth > 0:
            return error("Sub-agents are not available here (sub-agents cannot launch sub-agents).")
        final, stats = await runner.run(args.prompt, args.description, ctx)
        footer = (
            f"\n\n[sub-agent finished: {stats['iterations']} model calls, {stats['tool_calls']} tool calls, "
            f"${stats['cost']:.4f}, stop={stats['stop']}]"
        )
        if not final.strip():
            return error("The sub-agent returned no report." + footer, summary="no report")
        return ToolResult(
            final.strip() + footer,
            summary=f"{stats['tool_calls']} tool calls · ${stats['cost']:.4f}",
            preview=final.strip().splitlines()[0][:160],
        )
