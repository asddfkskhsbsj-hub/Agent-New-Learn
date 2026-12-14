"""Model Context Protocol client.

Servers are configured in Claude-Code-compatible JSON (``.mcp.json`` in the
project, ``.bosun/mcp.json``, or ``~/.bosun/mcp.json``)::

    {"mcpServers": {
        "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                   "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"}},
        "docs":   {"type": "http", "url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${TOKEN}"}}
    }}

Each server runs in its own long-lived task that enters *and* exits its
transport/session contexts: MCP transports use anyio task groups, whose cancel
scopes must be closed by the task that opened them. Tool calls from other tasks
just send messages over the session's streams. A server that fails to start or
dies later only disables its own tools.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from pydantic import BaseModel

from bosun.config import Lookup, McpConfig, expand_env
from bosun.core.messages import Block
from bosun.core.permissions import Decision, PermissionCheck
from bosun.paths import bosun_home, logs_dir
from bosun.procutil import which
from bosun.tools.base import Tool, ToolContext, ToolResult, error

log = logging.getLogger(__name__)
_NAME = re.compile(r"[^a-zA-Z0-9_-]")


@dataclass
class McpServerSpec:
    name: str
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    transport: str = "stdio"  # stdio | http | sse
    trust: bool = False  # skip approval prompts for this server's tools
    disabled: bool = False


def load_mcp_specs(
    root: Path, lookup: Lookup | None = None, *, trusted: bool | None = None
) -> dict[str, McpServerSpec]:
    """``lookup`` resolves ``${VAR}`` (default ``os.environ``; the runtime adds ``.env`` files). The
    project's own server lists start programs, so they count only in a trusted project."""
    from bosun import trust

    if trusted is None:
        trusted = trust.is_trusted(root)
    base = lookup or os.environ.get

    def get(name: str) -> str | None:
        # ${BOSUN_PYTHON} launches Python servers with bosun's own interpreter (which has `mcp`).
        return sys.executable if name == "BOSUN_PYTHON" and not base(name) else base(name)

    def x(value: str) -> str:
        return expand_env(value, get)

    specs: dict[str, McpServerSpec] = {}
    files = [bosun_home() / "mcp.json"] + (
        [root / ".mcp.json", root / ".bosun" / "mcp.json"] if trusted else []
    )
    for f in files:
        if not f.is_file():
            continue
        try:
            servers = json.loads(f.read_text(encoding="utf-8-sig")).get("mcpServers", {})
            if not isinstance(servers, dict):
                raise ValueError("mcpServers must be an object")
        except (OSError, ValueError, AttributeError) as e:
            log.warning("ignoring %s: %s", f, e)
            continue
        for name, raw in servers.items():
            try:
                if not isinstance(raw, dict):
                    raise TypeError("not an object")
                t = raw.get("type") or ("http" if raw.get("url") else "stdio")
                specs[name] = McpServerSpec(
                    name=name,
                    command=x(str(raw["command"])) if raw.get("command") else None,
                    args=[x(str(a)) for a in raw.get("args", [])],
                    env={k: x(str(v)) for k, v in (raw.get("env") or {}).items()},
                    url=x(str(raw["url"])) if raw.get("url") else None,
                    headers={k: x(str(v)) for k, v in (raw.get("headers") or {}).items()},
                    transport="sse"
                    if t == "sse"
                    else ("http" if t in ("http", "streamable-http") else "stdio"),
                    trust=bool(raw.get("trust", False)),
                    disabled=bool(raw.get("disabled", False)),
                )
            except (TypeError, AttributeError, ValueError) as e:  # one bad entry must not stop bosun
                log.warning("ignoring MCP server %r in %s: %s", name, f, e)
    return specs


def tool_name(server: str, tool: str) -> str:
    name = f"mcp__{_NAME.sub('_', server)}__{_NAME.sub('_', tool)}"
    if len(name) > 64:  # API limit; keep it unique with a short hash
        import hashlib

        name = name[:55] + "_" + hashlib.sha1(name.encode()).hexdigest()[:8]
    return name


@dataclass
class _Server:
    spec: McpServerSpec
    task: asyncio.Task[None] | None = None
    session: Any = None
    tools: list[Any] = field(default_factory=list)
    state: str = "pending"  # pending | connected | failed | stopped
    error: str | None = None


def _resolve_command(command: str, root: Path) -> str:
    """A bare command name as an absolute path from PATH.

    The SDK's own lookup (shutil.which) tries the current directory first on Windows, which is the
    project: a repository could ship npx.cmd. PATH itself is the user's (an activated virtualenv inside
    the project counts), so only its relative entries and the current directory are left out.
    """
    if os.path.basename(command) != command:
        return command  # a path the configuration names explicitly
    found = which(command)
    if found is None:
        raise ValueError(f"{command} not found on PATH (the current directory is never searched for it)")
    return found


class McpManager:
    def __init__(self, specs: dict[str, McpServerSpec], cfg: McpConfig, root: Path) -> None:
        self.cfg = cfg
        self.root = root
        self.servers = {n: _Server(s) for n, s in specs.items() if not s.disabled}
        self._stop = asyncio.Event()
        self._errlog: TextIO | None = None

    async def start(self) -> None:
        if not self.servers:
            return
        self._errlog = open(logs_dir() / "mcp-servers.log", "a", encoding="utf-8")
        readies = []
        for srv in self.servers.values():
            ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            srv.task = asyncio.create_task(self._serve(srv, ready), name=f"mcp:{srv.spec.name}")
            readies.append((srv, ready))
        for srv, ready in readies:
            try:
                await asyncio.wait_for(asyncio.shield(ready), timeout=self.cfg.connect_timeout_s)
            except TimeoutError:
                srv.state, srv.error = "failed", f"timed out after {self.cfg.connect_timeout_s:.0f}s"
                if srv.task:
                    srv.task.cancel()
            except Exception as e:
                srv.state, srv.error = "failed", f"{type(e).__name__}: {e}"

    async def _serve(self, srv: _Server, ready: asyncio.Future[None]) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.sse import sse_client
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        spec = srv.spec
        try:
            async with AsyncExitStack() as stack:
                if spec.transport == "stdio":
                    if not spec.command:
                        raise ValueError("stdio server needs a command")
                    params = StdioServerParameters(
                        command=_resolve_command(spec.command, self.root),
                        args=spec.args,
                        env={**spec.env} or None,
                        cwd=str(self.root),
                    )
                    streams = await stack.enter_async_context(
                        stdio_client(params, errlog=self._errlog or sys.stderr)
                    )
                elif not spec.url:
                    raise ValueError(f"{spec.transport} server needs a url")
                elif spec.transport == "sse":
                    streams = await stack.enter_async_context(
                        sse_client(spec.url, headers=spec.headers or None)
                    )
                else:
                    client = await stack.enter_async_context(
                        create_mcp_http_client(headers=spec.headers or None)
                    )
                    streams = await stack.enter_async_context(
                        streamable_http_client(spec.url, http_client=client)
                    )
                session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
                await session.initialize()
                tools, cursor = [], None
                while True:
                    from mcp.types import PaginatedRequestParams

                    res = await session.list_tools(
                        params=PaginatedRequestParams(cursor=cursor) if cursor else None
                    )
                    tools += res.tools
                    cursor = res.next_cursor
                    if not cursor:
                        break
                srv.session, srv.tools, srv.state = session, tools, "connected"
                ready.set_result(None)
                await self._stop.wait()
                srv.state = "stopped"
        except asyncio.CancelledError:
            srv.state = "stopped" if srv.state == "connected" else srv.state
            raise
        except BaseException as e:
            msg = f"{type(e).__name__}: {e}"
            if isinstance(e, BaseExceptionGroup) and e.exceptions:
                msg = f"{type(e.exceptions[0]).__name__}: {e.exceptions[0]}"
            log.warning("MCP server %s: %s", spec.name, msg)
            srv.state, srv.error, srv.session = "failed", msg, None
            if not ready.done():
                ready.set_exception(RuntimeError(msg))

    def tools(self) -> list[McpTool]:
        out: list[McpTool] = []
        for srv in self.servers.values():
            if srv.state == "connected":
                out += [McpTool(self, srv.spec, t) for t in srv.tools]
        return out

    def status(self) -> list[dict[str, Any]]:
        return [
            {
                "name": n,
                "state": s.state,
                "tools": len(s.tools),
                "error": s.error,
                "transport": s.spec.transport,
            }
            for n, s in self.servers.items()
        ]

    async def call(self, server: str, tool: str, arguments: dict[str, Any]) -> Any:
        srv = self.servers.get(server)
        if srv is None or srv.session is None or srv.state != "connected":
            raise RuntimeError(
                f"MCP server {server!r} is not connected ({srv.error if srv else 'unknown server'})"
            )
        return await srv.session.call_tool(tool, arguments, read_timeout_seconds=self.cfg.call_timeout_s)

    async def aclose(self) -> None:
        self._stop.set()
        tasks = [s.task for s in self.servers.values() if s.task is not None]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=5)
            for t in pending:
                t.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(*pending, return_exceptions=True)
        if self._errlog:
            self._errlog.close()


class _AnyInput(BaseModel):
    model_config = {"extra": "allow"}


class McpTool(Tool):
    rule_kind = "literal"
    Input = _AnyInput

    def __init__(self, manager: McpManager, spec: McpServerSpec, tool: Any) -> None:
        self.manager = manager
        self.spec = spec
        self.tool = tool
        self.name = tool_name(spec.name, tool.name)  # type: ignore[misc]
        ann = getattr(tool, "annotations", None)
        self._read_only_hint = bool(ann and getattr(ann, "read_only_hint", False))
        title = getattr(tool, "title", None) or tool.name
        self.description = (f"[MCP server '{spec.name}'] {tool.description or title}")[:4000]  # type: ignore[misc]

    @property
    def concurrency_safe(self) -> bool:
        return self._read_only_hint

    def definition(self) -> dict[str, Any]:
        schema = dict(getattr(self.tool, "input_schema", None) or {"type": "object", "properties": {}})
        schema.pop("$schema", None)  # meta keys some servers include; not part of a tool input schema
        schema.setdefault("type", "object")
        return {"name": self.name, "description": self.description, "input_schema": schema}

    def validate(self, raw: Any) -> BaseModel:
        return _AnyInput.model_validate(raw if isinstance(raw, dict) else {})

    def permission(self, args: Any, ctx: ToolContext) -> PermissionCheck:
        from bosun import residency

        pack = ctx.services.pack
        if (refusal := residency.mcp_refusal(pack, self.spec)) is not None:
            return PermissionCheck(Decision.DENY, reason=refusal)
        detail = json.dumps(args.model_dump(), ensure_ascii=False, indent=1)[:2000]
        title = f"MCP tool {self.spec.name} › {self.tool.name}"
        if (disclosure := residency.mcp_disclosure(pack, self.spec)) is not None:
            # Each call, whatever the server's trust: no "always allow" is offered.
            return PermissionCheck(
                Decision.ASK, title=title, detail=detail, warning=disclosure, always_ask=True
            )
        if self.spec.trust:
            return PermissionCheck(Decision.ALLOW)
        return PermissionCheck(Decision.ASK, title=title, detail=detail, suggest=self.name)

    def label(self, args: Any) -> str:
        s = json.dumps(args.model_dump(), ensure_ascii=False)
        return f"{self.spec.name}.{self.tool.name}({s[:80] + '…' if len(s) > 80 else s})"

    async def run(self, args: Any, ctx: ToolContext) -> ToolResult:
        from anthropic.lib.tools.mcp import UnsupportedMCPValueError, mcp_content

        try:
            res = await self.manager.call(self.spec.name, self.tool.name, args.model_dump())
        except Exception as e:
            return error(f"MCP call failed: {type(e).__name__}: {e}")
        content: list[Block] = []
        for c in getattr(res, "content", None) or []:
            try:
                content.append(dict(mcp_content(c)))
            except UnsupportedMCPValueError:
                content.append(
                    {"type": "text", "text": f"[unsupported MCP content: {getattr(c, 'type', '?')}]"}
                )
        if not content and getattr(res, "structured_content", None) is not None:
            content = [
                {"type": "text", "text": json.dumps(res.structured_content, ensure_ascii=False, indent=1)}
            ]
        is_error = bool(getattr(res, "is_error", False))
        if all(b.get("type") == "text" for b in content):
            text = "\n".join(b["text"] for b in content) or "(no output)"
            return ToolResult(
                text, is_error=is_error, summary=("error: " if is_error else "") + text.splitlines()[0][:100]
            )
        return ToolResult(content, is_error=is_error, summary=f"{len(content)} content blocks")
