"""Memory tools: memory_save, memory_search, memory_delete."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from bosun.core.permissions import Decision, PermissionCheck
from bosun.tools.base import Tool, ToolContext, ToolResult, error


class MemorySaveInput(BaseModel):
    content: str = Field(description="One self-contained sentence worth remembering in future sessions.")
    kind: Literal["preference", "fact", "procedure"] = Field(
        "fact",
        description="preference: how the user likes "
        "things done; fact: about the project/user; procedure: how to do something.",
    )
    scope: Literal["user", "project"] = Field(
        "project", description="user: holds across all projects; project: this project only."
    )
    importance: int = Field(3, description="1 (minor) to 5 (critical).")


class MemorySave(Tool):
    name = "memory_save"
    description = (
        "Save a durable memory for future sessions: user preferences, project conventions, decisions with their "
        "reasons, non-obvious commands or pitfalls. Don't save secrets, transient task details, or anything "
        "already documented in the repository. Near-duplicates are merged automatically."
    )
    Input = MemorySaveInput
    plan_safe = True

    def permission(self, args: MemorySaveInput, ctx: ToolContext) -> PermissionCheck:
        return PermissionCheck(Decision.ALLOW)  # internal state; visible to the user in the transcript

    def label(self, args: MemorySaveInput) -> str:
        return f"memory_save({args.scope}: {args.content[:70]})"

    async def run(self, args: MemorySaveInput, ctx: ToolContext) -> ToolResult:
        store = ctx.services.memory
        if store is None:
            return error("Long-term memory is disabled.")
        try:
            mid, created = await store.add(
                args.content,
                kind=args.kind,
                scope=args.scope,
                importance=args.importance,
                source_session=ctx.session.id,
            )
        except ValueError as e:
            return error(f"Not saved: {e}.")
        verb = "Saved" if created else "Merged into existing"
        note = (
            " It is kept for this project only: this pack's data stays here."
            if args.scope == "user" and not store.user_scope
            else ""
        )
        return ToolResult(f"{verb} memory #{mid}.{note}", summary=f"{verb.lower()} #{mid}")


class MemorySearchInput(BaseModel):
    query: str
    k: int = Field(8, description="Maximum results.")
    include_episodes: bool = Field(True, description="Include summaries of earlier sessions.")


class MemorySearch(Tool):
    name = "memory_search"
    description = (
        "Search long-term memory from earlier sessions (preferences, project facts, procedures, and summaries of "
        "past work). Use it when the user refers to something from a previous session or when past decisions "
        "may matter."
    )
    Input = MemorySearchInput
    read_only = True

    def label(self, args: MemorySearchInput) -> str:
        return f"memory_search({args.query[:80]})"

    async def run(self, args: MemorySearchInput, ctx: ToolContext) -> ToolResult:
        store = ctx.services.memory
        if store is None:
            return error("Long-term memory is disabled.")
        kinds = None if args.include_episodes else ("preference", "fact", "procedure")
        hits = await store.search(args.query, min(args.k, 20), kinds=kinds)
        if not hits:
            return ToolResult("No matching memories.", summary="No matches")
        return ToolResult("\n".join(m.render() for m, _ in hits), summary=f"Found {len(hits)} memories")


class MemoryDeleteInput(BaseModel):
    id: int = Field(description="The memory id (from memory_search or a recalled-memories block).")


class MemoryDelete(Tool):
    name = "memory_delete"
    description = (
        "Delete a long-term memory that is wrong or obsolete (for example after the user corrects it)."
    )
    Input = MemoryDeleteInput
    plan_safe = True

    def permission(self, args: MemoryDeleteInput, ctx: ToolContext) -> PermissionCheck:
        return PermissionCheck(Decision.ALLOW)

    async def run(self, args: MemoryDeleteInput, ctx: ToolContext) -> ToolResult:
        store = ctx.services.memory
        if store is None:
            return error("Long-term memory is disabled.")
        if store.delete(args.id):
            return ToolResult(f"Deleted memory #{args.id}.", summary=f"deleted #{args.id}")
        return error(f"No memory #{args.id} visible from this project.")
