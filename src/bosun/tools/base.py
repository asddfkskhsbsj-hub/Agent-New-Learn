"""Tool abstraction.

A tool is a pydantic input model + an async ``run``. Class attributes describe
how the harness may schedule and gate it (read-only tools run in parallel and
are auto-approved inside the workspace; file-editing tools are auto-approved in
accept-edits mode). Schemas are generated from the input model and cleaned
(inlined refs, no titles) for the API.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ValidationError

from bosun.core.messages import Block
from bosun.paths import expand_user

if TYPE_CHECKING:
    from bosun.config import Settings
    from bosun.core.events import Event
    from bosun.core.permissions import ApprovalRequest, ApprovalResponse, PermissionCheck, PermissionEngine
    from bosun.core.session import Session


@dataclass(slots=True)
class ToolResult:
    content: str | list[Block]
    is_error: bool = False
    summary: str = ""  # one line for the UI ("Read 120 lines")
    preview: str = ""  # a few lines shown under the call
    display: dict[str, Any] | None = None  # rich rendering hint, e.g. {"kind": "diff", "diff": ...}


def error(message: str, summary: str | None = None) -> ToolResult:
    return ToolResult(message, is_error=True, summary=summary or message.splitlines()[0][:120])


class FileTracker:
    """Remembers the on-disk state of files the agent has read or written.

    Edits are refused if the agent never read the file, or if it changed on
    disk since (an editor, a formatter, git) — the classic silent-clobber bug.
    """

    def __init__(self) -> None:
        self._seen: dict[str, tuple[int, int]] = {}

    @staticmethod
    def _stat(p: Path) -> tuple[int, int] | None:
        try:
            st = p.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def record(self, p: Path) -> None:
        if (st := self._stat(p)) is not None:
            self._seen[str(p.resolve())] = st

    def check_fresh(self, p: Path) -> str | None:
        key = str(p.resolve())
        if key not in self._seen:
            return f"You must read {p.name} with read_file before modifying it."
        if self._stat(p) != self._seen[key]:
            return f"{p.name} changed on disk since you last read it. Read it again before modifying it."
        return None


@dataclass
class Services:
    """Optional subsystems, wired by the runtime. Tools check for ``None``."""

    sql: Any = None
    knowledge: Any = None
    memory: Any = None
    mcp: Any = None
    subagents: Any = None  # SubagentRunner
    pack: Any = None  # the active domain pack (bosun.packs.Pack), if any
    redactor: Any = (
        None  # bosun.redact.Redactor when the pack or config redacts: for what a tool shows or saves itself
    )


@dataclass
class ToolContext:
    root: Path
    settings: Settings
    session: Session
    files: FileTracker
    services: Services
    permissions: PermissionEngine
    emit: Callable[[Event], None] = lambda e: None
    approve: Callable[[ApprovalRequest], Awaitable[ApprovalResponse]] | None = None
    shared: dict[str, Any] = field(default_factory=dict)  # agent-wide mutable state (cwd, ...)
    tool_use_id: str = ""
    depth: int = 0  # 0 = lead agent, 1 = sub-agent

    @property
    def cwd(self) -> Path:
        return self.shared.get("cwd") or self.root

    @cwd.setter
    def cwd(self, value: Path) -> None:
        self.shared["cwd"] = value

    def resolve(self, path: str) -> Path:
        p = expand_user(path)
        if p is None:
            raise ValueError(f"cannot resolve {path!r}: use an absolute path or one relative to the project")
        return (p if p.is_absolute() else self.cwd / p).resolve()


class Tool:
    name: ClassVar[str]
    description: ClassVar[str]
    Input: ClassVar[type[BaseModel]]
    read_only: ClassVar[bool] = False
    rule_kind: ClassVar[str] = "literal"  # how rule patterns match: command | path | domain | literal
    # Rules written for another tool that also govern this one: run_checks runs shell commands, so
    # `bash(...)` allow and deny rules apply to it exactly as to bash (its own name works too).
    rule_name: ClassVar[str | None] = None
    edits_files: ClassVar[bool] = False
    plan_safe: ClassVar[bool] = False  # usable in plan mode even though not read-only

    @property
    def concurrency_safe(self) -> bool:
        return self.read_only

    def call_is_concurrency_safe(self, raw_input: Any) -> bool:
        """Whether this particular call may run in parallel with its neighbours (default: per tool)."""
        return self.concurrency_safe

    def definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description.strip(),
            "input_schema": clean_schema(self.Input),
        }

    def validate(self, raw: Any) -> BaseModel:
        return self.Input.model_validate(raw if isinstance(raw, dict) else {})

    def permission(self, args: Any, ctx: ToolContext) -> PermissionCheck:
        from bosun.core.permissions import Decision, PermissionCheck

        return PermissionCheck(Decision.ALLOW if self.read_only else Decision.ASK)

    def hook_input(self, args: Any, raw: Any, ctx: ToolContext) -> Any:
        """The ``tool_input`` Pre/PostToolUse hooks see (default: the model's input as sent)."""
        return raw

    def label(self, args: Any) -> str:
        first = next(iter(args.model_dump(exclude_none=True).values()), "")
        s = first if isinstance(first, str) else json.dumps(first, ensure_ascii=False)
        s = " ".join(s.split())
        return f"{self.name}({s[:80] + '…' if len(s) > 80 else s})"

    async def run(self, args: Any, ctx: ToolContext) -> ToolResult:  # pragma: no cover - abstract
        raise NotImplementedError


def format_validation_error(e: ValidationError) -> str:
    parts = []
    for err in e.errors()[:6]:
        loc = ".".join(str(x) for x in err.get("loc", ())) or "(input)"
        parts.append(f"- {loc}: {err.get('msg')}")
    return "Invalid tool input:\n" + "\n".join(parts)


def clean_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Pydantic JSON schema -> compact, ref-free schema for the API."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                target = defs[node["$ref"].split("/")[-1]]
                merged = {**copy.deepcopy(target), **{k: v for k, v in node.items() if k != "$ref"}}
                return walk(merged)
            out = {}
            for k, v in node.items():
                if k == "title" and isinstance(v, str):
                    continue
                if k == "default" and v is None:
                    continue
                out[k] = walk(v)
            # Optional[X] renders as anyOf [X, null]; collapse to X for a simpler schema.
            if "anyOf" in out:
                non_null = [s for s in out["anyOf"] if s != {"type": "null"}]
                if len(non_null) == 1 and len(out["anyOf"]) == 2:
                    rest = {k: v for k, v in out.items() if k != "anyOf"}
                    return {**non_null[0], **rest}
            return out
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node

    cleaned = walk(schema)
    cleaned.setdefault("type", "object")
    cleaned.setdefault("properties", {})
    return cleaned


class ToolRegistry:
    def __init__(self, tools: list[Tool] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        for t in tools or []:
            self.add(t)

    def add(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool name {tool.name!r}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self._tools[n] for n in self.names())

    def __len__(self) -> int:
        return len(self._tools)

    def definitions(self) -> list[dict[str, Any]]:
        # Deterministic order: the tool list renders first in the prompt, so any
        # reordering would invalidate the whole prompt cache.
        return [self._tools[n].definition() for n in self.names()]
