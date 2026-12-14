"""A tiny MCP server for trying bosun's MCP integration (and for its tests).

Register it in .mcp.json at your project root:

    {"mcpServers": {"demo": {"command": "python", "args": ["examples/mcp_server_demo.py"]}}}
"""

from __future__ import annotations

from datetime import UTC, datetime

from mcp.server.mcpserver import MCPServer

server = MCPServer("demo")


@server.tool()
def word_count(text: str) -> str:
    """Count the words, lines and characters in a piece of text."""
    return f"{len(text.split())} words, {text.count(chr(10)) + 1} lines, {len(text)} characters"


@server.tool()
def utc_now() -> str:
    """Return the current UTC time in ISO 8601 format."""
    return datetime.now(UTC).isoformat(timespec="seconds")


@server.tool()
def fail(reason: str = "requested failure") -> str:
    """Always raises (used to test error propagation)."""
    raise RuntimeError(reason)


if __name__ == "__main__":
    server.run()
