import json
import sys
from pathlib import Path

from rein.config import McpConfig, Settings
from rein.core.permissions import Decision, PermissionEngine
from rein.core.session import Session
from rein.llm.fake import text, tool
from rein.tools.base import FileTracker, Services, ToolContext
from rein.tools.mcp import McpManager, McpServerSpec, load_mcp_specs, tool_name

from .conftest import collect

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
    from rein.llm.fake import FakeProvider
    from rein.runtime import Runtime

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


def test_rein_python_placeholder(project):
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"py": {"command": "${REIN_PYTHON}", "args": ["s.py"]}}})
    )
    assert load_mcp_specs(project)["py"].command == sys.executable
