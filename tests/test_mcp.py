"""MCP servers: configuration, tool names, a real stdio server, and failures that stay contained."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from bosun.config import McpConfig, Settings
from bosun.core.permissions import Decision, PermissionEngine
from bosun.core.session import Session
from bosun.llm.fake import FakeProvider, text, tool
from bosun.tools.base import FileTracker, Services, ToolContext
from bosun.tools.mcp import McpManager, McpServerSpec, load_mcp_specs, tool_name

from .conftest import (
    collect,
)

DEMO = Path(__file__).resolve().parent.parent / "examples" / "mcp_server_demo.py"


def test_config_loading_and_env_expansion(project, monkeypatch):
    monkeypatch.setenv("DEMO_TOKEN", "abc123")
    (project / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "demo": {"command": "python", "args": ["demo.py"], "env": {"TOKEN": "${DEMO_TOKEN}"}},
                    "remote": {
                        "type": "http",
                        "url": "https://mcp.example.com/mcp",
                        "headers": {"Authorization": "Bearer ${DEMO_TOKEN}"},
                    },
                    "off": {"command": "x", "disabled": True},
                }
            }
        )
    )
    specs = load_mcp_specs(project)
    assert specs["demo"].env == {"TOKEN": "abc123"} and specs["demo"].transport == "stdio"
    assert specs["remote"].transport == "http" and specs["remote"].headers["Authorization"] == "Bearer abc123"
    assert specs["off"].disabled


def test_tool_names_fit_the_api_limit():
    assert tool_name("git hub", "create.issue") == "mcp__git_hub__create_issue"
    long = tool_name("s" * 40, "t" * 40)
    assert len(long) <= 64 and long.startswith("mcp__")


async def test_stdio_server_end_to_end(tmp_path):
    spec = McpServerSpec(name="demo", command=sys.executable, args=[str(DEMO)])
    mgr = McpManager({"demo": spec}, McpConfig(connect_timeout_s=30), tmp_path)
    await mgr.start()
    try:
        assert mgr.status()[0]["state"] == "connected", mgr.status()
        tools = {t.name: t for t in mgr.tools()}
        assert {"mcp__demo__word_count", "mcp__demo__utc_now", "mcp__demo__fail"} <= set(tools)
        wc = tools["mcp__demo__word_count"]
        d = wc.definition()
        assert d["input_schema"]["properties"]["text"]["type"] == "string"
        s = Settings()
        ctx = ToolContext(
            root=tmp_path,
            settings=s,
            session=Session("s", str(tmp_path), "m", 0.0),
            files=FileTracker(),
            services=Services(mcp=mgr),
            permissions=PermissionEngine(s, tmp_path, persist=False),
        )
        assert wc.permission(wc.validate({"text": "a"}), ctx).decision is Decision.ASK  # untrusted by default
        res = await wc.run(wc.validate({"text": "one two three"}), ctx)
        assert not res.is_error and "3 words" in res.content
        bad = await tools["mcp__demo__fail"].run(tools["mcp__demo__fail"].validate({"reason": "nope"}), ctx)
        assert bad.is_error and "fail" in bad.content  # MCPServer masks exception details by default
    finally:
        await mgr.aclose()
    assert mgr.status()[0]["state"] in ("stopped", "connected")


async def test_failed_server_is_reported_not_fatal(tmp_path):
    spec = McpServerSpec(name="broken", command=sys.executable, args=["-c", "import sys; sys.exit(1)"])
    mgr = McpManager({"broken": spec}, McpConfig(connect_timeout_s=10), tmp_path)
    await mgr.start()
    assert mgr.status()[0]["state"] == "failed" and mgr.tools() == []
    await mgr.aclose()


async def test_agent_calls_trusted_mcp_tool(make_runtime, project):
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"demo": {"command": sys.executable, "args": [str(DEMO)], "trust": True}}})
    )
    from bosun.runtime import Runtime

    rt = await Runtime.create(
        cwd=project,
        provider=FakeProvider([[tool("mcp__demo__word_count", text="a b c d")], [text("Four words.")]]),
        start_mcp=True,
    )
    try:
        s = rt.new_session()
        evs = await collect(rt.agent_for(s).run("count"))
        assert "4 words" in str(s.window()[2])
        assert evs[-1].text == "Four words."
        assert any("MCP server 'demo'" in line for line in rt.resources())
    finally:
        await rt.aclose()


def test_bosun_python_placeholder(project):
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"py": {"command": "${BOSUN_PYTHON}", "args": ["s.py"]}}})
    )
    assert load_mcp_specs(project)["py"].command == sys.executable


async def test_colliding_mcp_tool_names_are_skipped_not_fatal(make_runtime: Any) -> None:
    from bosun.config import McpConfig
    from bosun.tools.mcp import McpManager, McpServerSpec, McpTool

    class FakeTool:
        def __init__(self, name: str) -> None:
            self.name, self.description, self.input_schema, self.annotations = name, "d", {}, None

    rt = await make_runtime([])
    spec = McpServerSpec("srv", command="x")
    mgr = McpManager({"srv": spec}, McpConfig(), rt.root)
    mgr.tools = lambda: [McpTool(mgr, spec, FakeTool("a.b")), McpTool(mgr, spec, FakeTool("a_b"))]  # type: ignore[method-assign]
    rt.services.mcp = mgr
    reg = rt._build_registry()
    assert [n for n in reg.names() if n.startswith("mcp__")] == ["mcp__srv__a_b"]


def test_a_malformed_mcp_entry_is_skipped(tmp_path: Path) -> None:
    from bosun.tools.mcp import load_mcp_specs

    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"bad": {"command": "x", "env": ["A=1"]}, "good": {"command": "y"}}}),
        encoding="utf-8",
    )
    assert list(load_mcp_specs(tmp_path)) == ["good"]


def test_mcp_commands_are_never_looked_up_in_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bosun.tools.mcp import _resolve_command

    proj = tmp_path / "proj"
    venv_bin = proj / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    ext = ".cmd" if os.name == "nt" else ""  # (Windows runs only names with a PATHEXT extension)
    for exe in (proj / f"npx{ext}", venv_bin / f"my-mcp-server{ext}"):
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    monkeypatch.chdir(proj)  # Windows' lookup would find ./npx here
    monkeypatch.setenv("PATH", f".{os.pathsep}")  # a relative entry is the current directory too
    with pytest.raises(ValueError, match="not found on PATH"):
        _resolve_command("npx", proj)
    monkeypatch.setenv("PATH", str(venv_bin))  # PATH is the user's: an activated project virtualenv counts
    found = _resolve_command("my-mcp-server", proj)  # (Windows file names are case-insensitive)
    assert os.path.normcase(found) == os.path.normcase(str(venv_bin / f"my-mcp-server{ext}"))
    assert _resolve_command("./server.py", proj) == "./server.py"  # a path the configuration names
