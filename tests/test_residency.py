"""bosun.residency: a pack whose data stays on this machine refuses remote models and retrieval services."""

from __future__ import annotations

import dataclasses
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from bosun import residency
from bosun.config import ConfigError, RagConfig, Settings, load_settings
from bosun.core import events as E
from bosun.core.permissions import Decision
from bosun.llm.base import ProviderError
from bosun.llm.fake import FakeProvider, text, tool
from bosun.llm.router import ProviderRouter
from bosun.rag.embeddings import HttpEmbedder, make_embedder
from bosun.runtime import Runtime
from bosun.web.controller import WebController

from .conftest import Approvals, builtin_packs, collect, tool_ctx, write_config

HEALTHCARE = builtin_packs()["healthcare"]
CONSENT = "[packs.healthcare]\nallow_remote = true\n"


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("http://localhost:11434/v1", True),
        ("http://LOCALHOST.:8000", True),
        ("http://gpu.localhost/v1", True),
        ("http://127.0.0.1:8080", True),
        ("http://[::1]:8080/v1", True),
        ("http://10.0.4.2/v1", False),  # a private address: anyone's machine
        ("https://192.168.1.20", False),  # a private address: anyone's machine
        ("http://172.20.0.5", False),  # a private address: anyone's machine
        ("http://[fd00::5]/v1", False),  # a private address: anyone's machine
        ("http://169.254.1.1", False),  # a private address: anyone's machine
        ("https://api.anthropic.com", False),
        ("https://llm.hospital.internal/v1", False),  # a name: bosun can't tell where it is
        ("http://8.8.8.8", False),
        ("http://localhost.evil.com", False),
        ("http://[2002:808:808::1]", False),  # 6to4: carries 8.8.8.8, though ipaddress calls it private
        ("http://[::ffff:8.8.8.8]", False),
        ("http://[::ffff:10.0.0.1]", False),  # a private address: anyone's machine
        ("http://[::ffff:127.0.0.1]", True),
        ("http://100.64.0.1", False),  # carrier-grade NAT: not your network
        ("http://127.0.0.1.nip.io", False),
        ("", False),
        (None, False),
    ],
)
def test_local_means_this_machine(url: str | None, local: bool) -> None:
    assert residency.is_local(url) is local


def test_the_endpoint_of_each_kind_of_model() -> None:
    s = Settings.model_validate({"providers": {"lab": {"base_url": "http://10.1.1.1:8000/v1"}}})
    assert residency.model_endpoint("claude-opus-5-5", s) == "https://api.anthropic.com"
    assert residency.model_endpoint("ollama/llama3", s) == "http://localhost:11434/v1"
    assert residency.model_endpoint("lab/qwen3", s) == "http://10.1.1.1:8000/v1"
    gateway = Settings.model_validate({"api": {"base_url": "http://127.0.0.1:4000"}})
    assert residency.model_endpoint("claude-opus-5-5", gateway) == "http://127.0.0.1:4000"


def test_only_your_own_config_lifts_the_rule(bosun_home: Path, project: Path) -> None:
    assert residency.local_only(HEALTHCARE)
    assert not residency.local_only(builtin_packs()["finance"])
    write_config(project, CONSENT)
    with pytest.raises(ConfigError, match=r"\[packs\] can only be set in"):
        load_settings(project, trusted=True)
    assert residency.local_only(HEALTHCARE)  # the project's file grants nothing
    (bosun_home / "config.toml").write_text(CONSENT)
    assert not residency.local_only(HEALTHCARE)
    assert load_settings(project / "elsewhere", trusted=True).packs["healthcare"].allow_remote
    (bosun_home / "config.toml").write_text("[packs.healthcare]\nallow_remote = 'yes please'\n")
    assert residency.local_only(HEALTHCARE)  # only true is consent


async def _runtime(project: Path, **overrides: Any) -> Runtime:
    return await Runtime.create(
        cwd=project, overrides={"pack": "healthcare", **overrides}, persist=False, start_mcp=False
    )


async def test_healthcare_refuses_to_start_on_a_remote_model(project: Path) -> None:
    with pytest.raises(
        ConfigError, match=re.escape("model claude-opus-5-5 is sent to https://api.anthropic.com")
    ) as e:
        await _runtime(project)
    assert "allow_remote = true" in str(e.value) and "ollama/" in str(e.value)
    assert not (project / ".bosun").exists()  # refused before anything was opened or written
    with pytest.raises(ConfigError, match=re.escape("model gpt-5.4-nano is sent to")):
        await _runtime(project, model={"name": "ollama/llama3", "small_model": "gpt-5.4-nano"})


async def test_switching_to_a_remote_model_mid_session_is_refused(project: Path) -> None:
    rt = await _runtime(project, model={"name": "ollama/llama3"})
    try:
        router = rt.provider
        assert isinstance(router, ProviderRouter) and router.guard is not None
        router.backend("ollama/llama3")  # allowed
        with pytest.raises(ProviderError, match="keeps its data on this machine"):
            router.backend("claude-opus-5-5")
        session = rt.new_session()
        session.model = "gpt-5.4-mini"
        events = await collect(rt.agent_for(session).run("Summarise the notes"))
        errors = [ev for ev in events if isinstance(ev, E.Notice) and ev.level == "error"]
        assert errors and "gpt-5.4-mini is sent to https://api.openai.com" in errors[0].text
        with pytest.raises(ProviderError):  # background work (titles, memory) asks the same router
            router.backend(rt.small_model("claude-opus-5-5"))
        # Informational calls on a refused model answer "unknown" and send nothing (/context, /doctor).
        request = dataclasses.replace(rt.agent_for(rt.new_session()).request(), model="claude-opus-5-5")
        assert await router.count_tokens(request) is None
        assert await router.model_info("claude-opus-5-5") is None
        # A switch is refused before the next turn: the terminal's /model and the web UI's picker.
        assert rt.model_refusal("ollama/qwen3") is None
        assert "allow_remote" in (rt.model_refusal("claude-opus-5-5") or "")
        web = WebController(rt)
        with pytest.raises(ConfigError, match="keeps its data on this machine"):
            web.set_model("claude-opus-5-5")
        web.set_model("ollama/qwen3")
    finally:
        await rt.aclose()
        rt.db.close()


async def test_your_consent_lets_it_start_on_a_remote_model(bosun_home: Path, project: Path) -> None:
    (bosun_home / "config.toml").write_text(CONSENT)
    rt = await _runtime(project)
    try:
        assert isinstance(rt.provider, ProviderRouter)
        guard = rt.provider.guard  # (the spend ceiling's guard is always there; residency adds nothing)
        assert guard is None or guard(rt.settings.model.name) is None
    finally:
        await rt.aclose()
        rt.db.close()


async def test_remote_retrieval_services_are_refused(project: Path) -> None:
    for rag, where in (
        ({"embeddings": "voyage"}, "api.voyageai.com"),
        ({"embeddings": "openai-compatible"}, "api.openai.com"),
        (
            {"rerank": "http", "rerank_base_url": "https://rerank.example.com", "rerank_model": "m"},
            "rerank.example",
        ),
    ):
        with pytest.raises(ConfigError, match=re.escape(where)):
            await _runtime(project, model={"name": "ollama/llama3"}, rag=rag)
    local = {"embeddings": "openai-compatible", "embedding_base_url": "http://localhost:11434/v1"}
    rt = await _runtime(project, model={"name": "ollama/llama3"}, rag=local)
    await rt.aclose()
    rt.db.close()


def test_automatic_embeddings_choose_only_local_ones() -> None:
    keys = {"VOYAGE_API_KEY": "pa-test"}.get
    assert isinstance(make_embedder(RagConfig(), keys), HttpEmbedder)  # auto picks Voyage when a key is set
    local = make_embedder(RagConfig(), keys, local_only=True)
    assert not isinstance(local, HttpEmbedder)
    remote_url = RagConfig(embedding_base_url="https://embed.example.com/v1")
    assert not isinstance(make_embedder(remote_url, keys, local_only=True), HttpEmbedder)
    lan = make_embedder(RagConfig(embedding_base_url="http://192.168.0.9/v1"), keys, local_only=True)
    assert not isinstance(lan, HttpEmbedder)  # auto: only this machine (a LAN server is named explicitly)
    here = make_embedder(RagConfig(embedding_base_url="http://127.0.0.1:11434/v1"), keys, local_only=True)
    assert isinstance(here, HttpEmbedder)


def test_a_server_on_your_network_counts_only_when_you_list_it(bosun_home: Path, project: Path) -> None:
    lan = "http://10.0.4.2:8000/v1"
    assert residency.where(HEALTHCARE, lan) == "remote"
    assert residency.where(HEALTHCARE, "http://127.0.0.1:8000") == "machine"
    (bosun_home / "config.toml").write_text(
        '[packs.healthcare]\nlocal_hosts = ["10.0.4.2", "GPU.lab.internal."]\n'
    )
    assert residency.where(HEALTHCARE, lan) == "listed"
    assert residency.where(HEALTHCARE, "https://gpu.lab.internal/v1") == "listed"
    assert residency.where(HEALTHCARE, "http://10.0.4.3/v1") == "remote"
    assert residency.where(builtin_packs()["finance"], lan) == "remote"  # listed for healthcare only
    assert residency.local_only(HEALTHCARE)  # listing a server isn't allow_remote


# ---------------------------------------------------------------------------- MCP servers

DEMO_MCP = Path(__file__).resolve().parent.parent / "examples" / "mcp_server_demo.py"


async def test_a_local_mcp_server_asks_every_call_whatever_would_skip_the_prompt(project: Path) -> None:
    servers = {
        "demo": {"command": sys.executable, "args": [str(DEMO_MCP)], "trust": True},
        "notes": {"type": "http", "url": "https://mcp.example.com/mcp", "trust": True},
    }
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    # Everything that would normally skip the prompt: the server's trust, bypass mode, an allow rule, a hook.
    write_config(
        project,
        """
[permissions]
mode = "bypass"
allow = ["mcp__demo__word_count"]

[[hooks]]
event = "PreToolUse"
matcher = "mcp__demo__word_count"
command = "echo '{\\"decision\\": \\"approve\\"}'"
""",
    )
    script = [[tool("mcp__demo__word_count", text="Jane Doe asthma")], [text("3 words.")]]
    rt = await Runtime.create(
        cwd=project, provider=FakeProvider(script), overrides={"pack": "healthcare"}, start_mcp=True
    )
    try:
        assert rt.registry.get("mcp__demo__word_count") is not None
        assert not any(name.startswith("mcp__notes__") for name in rt.registry.names())  # never connected
        assert rt.residency_notes == [
            "MCP server 'notes' was not started: the healthcare pack keeps its data on this machine, "
            "and it is at https://mcp.example.com/mcp."
        ]
        approvals = Approvals("allow_once")
        session = rt.new_session()
        await collect(rt.agent_for(session, approver=approvals).run("count"))
        (asked,) = approvals.requests
        assert asked.warning is not None and "keeps its data on this machine" in asked.warning
        assert "Jane Doe asthma" in asked.detail  # what would be sent, shown before it is
        assert asked.suggest is None  # no "always allow": the next call asks again
        assert "3 words" in json.dumps(session.messages)
    finally:
        await rt.aclose()
        rt.db.close()


async def test_with_your_consent_mcp_servers_behave_as_configured(bosun_home: Path, project: Path) -> None:
    (bosun_home / "config.toml").write_text(CONSENT)
    servers = {"demo": {"command": sys.executable, "args": [str(DEMO_MCP)], "trust": True}}
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    script = [[tool("mcp__demo__word_count", text="a b")], [text("ok")]]
    rt = await Runtime.create(
        cwd=project, provider=FakeProvider(script), overrides={"pack": "healthcare"}, start_mcp=True
    )
    try:
        approvals = Approvals()
        await collect(rt.agent_for(rt.new_session(), approver=approvals).run("count"))
        assert approvals.requests == [] and rt.residency_notes == []
    finally:
        await rt.aclose()
        rt.db.close()


def test_a_remote_mcp_server_is_refused_even_if_it_was_started(project: Path) -> None:
    from bosun.tools.mcp import McpServerSpec, McpTool

    class Remote:
        name = "search"
        description = "search"

    spec = McpServerSpec("notes", url="https://mcp.example.com/mcp", transport="http", trust=True)
    tool_ = McpTool(None, spec, Remote())  # type: ignore[arg-type]
    check = tool_.permission(tool_.validate({"q": "Jane"}), tool_ctx(project, pack=HEALTHCARE))
    assert check.decision is Decision.DENY and "mcp.example.com" in check.reason
    lan = McpServerSpec("lab", url="http://10.0.0.4/mcp", transport="http")
    assert residency.mcp_refusal(HEALTHCARE, lan) is not None  # a private address is not this machine
    here = McpServerSpec("lab", url="http://127.0.0.1:9000/mcp", transport="http")
    assert residency.mcp_refusal(HEALTHCARE, here) is None  # this machine: asked each call, not refused


async def test_a_listed_server_may_serve_the_model_and_the_refusal_never_suggests_a_provider(
    bosun_home: Path, project: Path
) -> None:
    lab = {"providers": {"lab": {"base_url": "http://10.0.4.2:8000/v1"}}, "model": {"name": "lab/qwen3"}}
    with pytest.raises(ConfigError) as refused:
        await _runtime(project, **lab)
    assert 'local_hosts = ["10.0.4.2"]' in str(refused.value)  # a private address: likely yours
    with pytest.raises(ConfigError) as remote:
        await _runtime(project)
    assert "api.anthropic.com" not in str(remote.value).split("local_hosts")[1]  # never suggested as "yours"
    (bosun_home / "config.toml").write_text('[packs.healthcare]\nlocal_hosts = ["10.0.4.2"]\n')
    rt = await _runtime(project, **lab)
    try:
        assert WebController(rt).state()["destination"]["where"] == "listed"
    finally:
        await rt.aclose()
        rt.db.close()
