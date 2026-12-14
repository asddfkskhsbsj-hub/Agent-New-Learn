"""The real SDK against a mocked HTTP transport: request shapes, stream parsing, resilience."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

from bosun.config import Settings
from bosun.core.messages import tool_result_block
from bosun.credentials import Credentials
from bosun.llm.anthropic_provider import (
    BETA_BLOCK_BINDING,
    BETA_COMPACTION,
    BETA_CONTEXT_EDITING,
    BETA_DISPLAY_UPDATES,
    BETA_FALLBACKS,
    AnthropicProvider,
    Features,
    make_client,
    server_tool_definitions,
)
from bosun.llm.base import ModelRequest, ProviderError, complete
from bosun.models import get_model
from bosun.providers import profiles


def sse(events: list[dict[str, Any]]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def message(
    blocks: list[dict[str, Any]],
    stop_reason: str = "end_turn",
    model: str = "claude-opus-5-5",
    usage: dict[str, Any] | None = None,
    final_usage: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    evs: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": usage
                or {
                    "input_tokens": 100,
                    "output_tokens": 1,
                    "cache_read_input_tokens": 50,
                    "cache_creation_input_tokens": 10,
                },
            },
        }
    ]
    for i, b in enumerate(blocks):
        t = b["type"]
        if t == "text":
            evs.append(
                {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}}
            )
            for j in range(0, len(b["text"]), 5):
                evs.append(
                    {
                        "type": "content_block_delta",
                        "index": i,
                        "delta": {"type": "text_delta", "text": b["text"][j : j + 5]},
                    }
                )
        elif t == "tool_use":
            evs.append(
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {"type": "tool_use", "id": b["id"], "name": b["name"], "input": {}},
                }
            )
            evs.append(
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(b["input"])},
                }
            )
        elif t == "thinking":
            evs.append(
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {"type": "thinking", "thinking": "", "signature": ""},
                }
            )
            evs.append(
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "thinking_delta", "thinking": b["thinking"]},
                }
            )
            evs.append(
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "signature_delta", "signature": "sig"},
                }
            )
        else:
            evs.append({"type": "content_block_start", "index": i, "content_block": b})
        evs.append({"type": "content_block_stop", "index": i})
    evs.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": final_usage or {"output_tokens": 20},
        }
    )
    evs.append({"type": "message_stop"})
    return evs


def error(
    status: int, etype: str, msg: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any], dict[str, str]]:
    return status, {"type": "error", "error": {"type": etype, "message": msg}}, headers or {}


class MockAPI:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[tuple[dict[str, str], dict[str, Any]]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append((dict(request.headers), json.loads(request.content or b"{}")))
        r = self.responses.pop(0)
        if isinstance(r, bytes):
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=r)
        status, body, headers = r
        return httpx2.Response(status, json=body, headers=headers)

    def betas(self, i: int = -1) -> set[str]:
        return {b.strip() for b in self.requests[i][0].get("anthropic-beta", "").split(",") if b.strip()}

    def body(self, i: int = -1) -> dict[str, Any]:
        return self.requests[i][1]


def provider_for(mock: MockAPI, **settings: Any) -> AnthropicProvider:
    s = Settings.model_validate(settings)
    client = AsyncAnthropic(
        api_key="sk-test",
        base_url="https://api.anthropic.com",
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(mock)),
    )
    return AnthropicProvider(s, client=client)


def request(model: str = "claude-opus-5-5", **kw: Any) -> ModelRequest:
    base: dict[str, Any] = dict(
        model=model,
        system=[{"type": "text", "text": "core", "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        tools=[
            {"name": "read_file", "description": "Read", "input_schema": {"type": "object", "properties": {}}}
        ],
        effort="medium",
        thinking_display="updates",
        context_editing={"edits": [{"type": "clear_tool_uses_20250919"}]},
    )
    base.update(kw)
    return ModelRequest(**base)


async def events_of(p: AnthropicProvider, req: ModelRequest) -> list[Any]:
    return [ev async for ev in p.stream(req)]


async def test_request_shape_for_opus_5_5():
    api = MockAPI(sse(message([{"type": "text", "text": "hello"}])))
    p = provider_for(api)
    req = request(server_tools=server_tool_definitions(Settings(), get_model("claude-opus-5-5")))
    await events_of(p, req)
    body = api.body()
    assert body["thinking"] == {
        "type": "adaptive",
        "display": "updates",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert body["output_config"] == {"effort": "medium"}
    assert body["fallbacks"] == "default"
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["stream"] is True
    assert body["tools"][0]["eager_input_streaming"] is True
    assert [t["type"] for t in body["tools"][1:]] == ["web_search_20260209", "web_fetch_20260209"]
    assert "eager_input_streaming" not in body["tools"][1]  # never on server tools
    assert not {"temperature", "top_p", "top_k"} & body.keys()  # rejected on API version 2026-10-21
    assert api.betas() == {BETA_DISPLAY_UPDATES, BETA_BLOCK_BINDING, BETA_FALLBACKS, BETA_CONTEXT_EDITING}


async def test_stream_parsing_and_cost():
    blocks = [
        {"type": "thinking", "thinking": "Checking the file."},
        {"type": "text", "text": "Reading it."},
        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.py"}},
    ]
    api = MockAPI(sse(message(blocks, stop_reason="tool_use")))
    evs = await events_of(provider_for(api), request())
    kinds = [e.kind for e in evs]
    assert kinds[0] == "thinking_start" and "tool_start" in kinds and kinds[-1] == "done"
    assert "".join(e.text for e in evs if e.kind == "text") == "Reading it."
    resp = evs[-1].response
    assert resp.stop_reason == "tool_use"
    assert resp.content == [
        {"type": "thinking", "thinking": "Checking the file.", "signature": "sig"},
        {"type": "text", "text": "Reading it."},
        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.py"}},
    ]
    u = resp.usage
    assert (u.input_tokens, u.output_tokens, u.cache_read, u.cache_write_5m) == (100, 20, 50, 10)
    assert u.prompt_tokens == 160
    assert u.cost_usd == pytest.approx((100 * 4 + 50 * 4 * 0.05 + 10 * 4 * 1.25 + 20 * 20) / 1e6)


async def test_rejected_beta_feature_is_disabled_and_request_retried():
    api = MockAPI(
        error(400, "invalid_request_error", "fallbacks: Extra inputs are not permitted"),
        sse(message([{"type": "text", "text": "ok"}])),
    )
    p = provider_for(api)
    evs = await events_of(p, request())
    assert any(e.kind == "retry" and "fallbacks" in e.text for e in evs)
    assert "fallbacks" in api.body(0) and "fallbacks" not in api.body(1)
    assert BETA_FALLBACKS not in api.betas(1)
    assert not p.features.fallbacks and "fallbacks" in p.features.disabled
    api.responses.append(sse(message([{"type": "text", "text": "again"}])))
    await events_of(p, request())
    assert "fallbacks" not in api.body(2)  # stays off for the rest of the session


async def test_unrelated_400_is_not_retried():
    api = MockAPI(error(400, "invalid_request_error", "messages.0: unexpected role"))
    with pytest.raises(ProviderError, match="unexpected role"):
        await events_of(provider_for(api), request())
    assert len(api.requests) == 1


async def test_overloaded_is_retried_with_retry_after():
    api = MockAPI(
        error(529, "overloaded_error", "Overloaded", {"retry-after": "0"}),
        sse(message([{"type": "text", "text": "ok"}])),
    )
    evs = await events_of(provider_for(api), request())
    assert [e.kind for e in evs if e.kind in ("retry", "reset")] == ["retry"]
    assert evs[-1].response.content == [{"type": "text", "text": "ok"}]


async def test_mid_stream_error_resets_partial_output():
    partial = message([{"type": "text", "text": "partial answer"}])[:3]
    broken = (
        sse(partial)
        + b'event: error\ndata: {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}\n\n'
    )
    api = MockAPI(broken, sse(message([{"type": "text", "text": "full answer"}])))
    p = provider_for(api)
    p.settings.api.max_retries = 2

    import bosun.llm.anthropic_provider as ap

    original = ap.backoff_delay
    ap.backoff_delay = lambda attempt, ra: 0.0  # type: ignore[assignment]  # keep the test fast
    try:
        evs = await events_of(p, request())
    finally:
        ap.backoff_delay = original
    kinds = [e.kind for e in evs]
    assert kinds.index("reset") < kinds.index("retry") < kinds.index("done")
    assert evs[-1].response.content == [{"type": "text", "text": "full answer"}]


async def test_prefix_mismatch_degrades_to_drop_block():
    api = MockAPI(
        error(
            400,
            "invalid_request_error",
            "messages.3.content.0: Invalid `signature` in `thinking` block. The block is bound to a different conversation.",
        ),
        sse(message([{"type": "text", "text": "ok"}])),
    )
    p = provider_for(api, api={"thinking_mismatch": "error"})
    await events_of(p, request())
    assert api.body(0)["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "error"}
    assert api.body(1)["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}


async def test_model_specific_shapes():
    api = MockAPI(
        sse(message([{"type": "text", "text": "a"}], model="claude-sonnet-5")),
        sse(message([{"type": "text", "text": "b"}], model="claude-haiku-4-5")),
    )
    p = provider_for(api)
    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "system", "content": "Plan mode is active."},
    ]
    await events_of(p, request("claude-sonnet-5", messages=msgs))
    body = api.body(0)
    assert body["messages"][1] == {
        "role": "user",
        "content": [{"type": "text", "text": "<system-reminder>\nPlan mode is active.\n</system-reminder>"}],
    }
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}  # no "updates" on this model
    assert "fallbacks" not in body
    await events_of(p, request("claude-haiku-4-5"))
    body = api.body(1)
    assert "thinking" not in body and "output_config" not in body


async def test_compaction_request_and_followups_carry_the_beta():
    comp = {"type": "compaction", "content": "summary", "signature": "sig"}
    api = MockAPI(
        sse(
            message(
                [comp],
                stop_reason="compaction",
                usage={"input_tokens": 0, "output_tokens": 0},
                final_usage={
                    "output_tokens": 0,
                    "iterations": [
                        {
                            "type": "compaction",
                            "input_tokens": 5000,
                            "output_tokens": 300,
                            "cache_read_input_tokens": 0,
                            "cache_creation_input_tokens": 0,
                        }
                    ],
                },
            )
        ),
        sse(message([{"type": "text", "text": "continuing"}])),
    )
    p = provider_for(api)
    resp = await complete(p, request(compaction={"type": "summarize", "instructions": "keep paths"}))
    body = api.body(0)
    assert body["compaction"] == {"type": "summarize", "instructions": "keep paths"}
    assert "context_management" not in body  # the two can't share a request
    assert BETA_COMPACTION in api.betas(0)
    assert resp.content == [comp] and resp.stop_reason == "compaction"
    assert resp.usage.input_tokens == 5000 and resp.usage.output_tokens == 300  # billed via iterations
    window = [
        {"role": "assistant", "content": [comp]},
        {"role": "user", "content": [{"type": "text", "text": "next"}]},
    ]
    await complete(p, request(messages=window))
    assert BETA_COMPACTION in api.betas(1) and BETA_CONTEXT_EDITING in api.betas(1)


async def test_fallback_block_and_iteration_billing():
    fb = {
        "type": "fallback",
        "from": {"model": "claude-opus-5-5"},
        "to": {"model": "claude-opus-5"},
        "trigger": {"type": "refusal", "category": "cyber"},
    }
    iterations = [
        {
            "type": "message",
            "model": "claude-opus-5-5",
            "input_tokens": 1000,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
        {
            "type": "fallback_message",
            "model": "claude-opus-5",
            "input_tokens": 1000,
            "output_tokens": 50,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    ]
    api = MockAPI(
        sse(
            message(
                [fb, {"type": "text", "text": "answer"}],
                model="claude-opus-5-5",
                final_usage={"output_tokens": 50, "iterations": iterations},
            )
        )
    )
    evs = await events_of(provider_for(api), request())
    assert any(e.kind == "fallback" for e in evs)
    resp = evs[-1].response
    assert resp.model == "claude-opus-5" and resp.fallback_served
    expected = (1000 * 4) / 1e6 + (1000 * 5 + 50 * 25) / 1e6  # each hop billed at its own model's price
    assert resp.usage.cost_usd == pytest.approx(expected)


async def test_custom_gateway_disables_eager_streaming():
    api = MockAPI(sse(message([{"type": "text", "text": "x"}])))
    s = Settings.model_validate({"api": {"base_url": "https://llm-gateway.internal.example"}})
    client = AsyncAnthropic(
        api_key="k",
        base_url="https://llm-gateway.internal.example",
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(api)),
    )
    await events_of(AnthropicProvider(s, client=client), request())
    assert "eager_input_streaming" not in api.body()["tools"][0]


async def test_betas_master_switch():
    api = MockAPI(sse(message([{"type": "text", "text": "x"}])))
    await events_of(provider_for(api, api={"betas": False}), request())
    assert api.betas() == set()
    assert api.body()["thinking"] == {"type": "adaptive", "display": "summarized"}


async def test_rejected_system_messages_are_negotiated_off():
    api = MockAPI(
        error(400, "invalid_request_error", "messages.1: role 'system' is not supported for this model"),
        sse(message([{"type": "text", "text": "ok"}])),
    )
    p = provider_for(api)
    history = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "system", "content": "Plan mode is now active."},
    ]
    events = [ev async for ev in p.stream(request(messages=history))]
    assert events[-1].kind == "done"
    assert any(m.get("role") == "system" for m in api.body(0)["messages"])
    resent = api.body(1)["messages"]
    assert all(m.get("role") != "system" for m in resent)
    assert "system-reminder" in resent[-1]["content"][0]["text"]
    assert "system_messages" in p.features.disabled


async def test_unknown_model_thinking_and_effort_are_negotiated_off():
    api = MockAPI(
        error(
            400, "invalid_request_error", "thinking.type: adaptive thinking is not supported on this model"
        ),
        error(400, "invalid_request_error", "output_config.effort: not supported on this model"),
        sse(message([{"type": "text", "text": "ok"}])),
    )
    p = provider_for(api)
    events = [ev async for ev in p.stream(request(model="claude-future-9"))]
    assert events[-1].kind == "done"
    assert "thinking" in api.body(0) and "thinking" not in api.body(2)
    assert "output_config" in api.body(1) and "output_config" not in api.body(2)


async def collect_stream(p: Any, req: Any) -> list[Any]:
    return [ev async for ev in p.stream(req)]


async def test_other_providers_blocks_never_reach_the_messages_api():
    api = MockAPI(sse(message([{"type": "text", "text": "ok"}])))
    p = provider_for(api)
    history = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "reasoning", "text": "deepseek thoughts", "provider": "deepseek"},
                {
                    "type": "tool_use",
                    "id": "call_1",
                    "name": "read_file",
                    "input": {},
                    "extra_content": {"google": {}},
                },
            ],
        },
        {"role": "user", "content": [tool_result_block("call_1", "data")]},
    ]
    await collect_stream(p, request(messages=history))
    assistant = api.body()["messages"][1]
    assert assistant["content"] == [{"type": "tool_use", "id": "call_1", "name": "read_file", "input": {}}]


def test_features_defaults():
    f = Features()
    assert f.thinking and f.effort and f.system_messages


def test_missing_key_fails_in_words_not_a_traceback(monkeypatch: pytest.MonkeyPatch):
    # SDK 2.x only noticed this when sending, as a bare TypeError that crashed `bosun -p`.
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", "/nonexistent-home-for-test")  # no `ant auth login` profile either
    from bosun.llm.base import AuthError

    with pytest.raises(AuthError, match="ANTHROPIC_API_KEY"):
        make_client(Settings(), Credentials(environ={}, files=[]), profiles()["anthropic"])


async def test_auth_error_points_to_keys_for_other_providers(monkeypatch: pytest.MonkeyPatch):
    from bosun.llm.base import AuthError, ModelRequest
    from bosun.llm.router import ProviderRouter

    router = ProviderRouter(
        Settings(), Credentials(environ={"DEEPSEEK_API_KEY": "sk-ds-0123456789abcdef"}, files=[])
    )
    monkeypatch.setattr(
        "bosun.llm.anthropic_provider.make_client",
        lambda *a, **k: (_ for _ in ()).throw(AuthError("No Anthropic credentials found.")),
    )
    req = ModelRequest(model="claude-opus-5-5", system=[], messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(AuthError) as info:
        [ev async for ev in router.stream(req)]
    assert "DeepSeek (DEEPSEEK_API_KEY)" in str(info.value) and "bosun -m deepseek-flash" in str(info.value)


def test_rejected_schema_does_not_disable_effort() -> None:
    from bosun.llm.anthropic_provider import AnthropicProvider

    p = AnthropicProvider(Settings())
    params = {"output_config": {"effort": "low", "format": {"type": "json_schema", "schema": {}}}}
    msg = "output_config.format.schema: unsupported keyword 'patternProperties'"
    assert p._feature_from_error(msg, {"effort"}, params) is None
    assert p._feature_from_error("output_config: effort is not supported", {"effort"}, params) == "effort"
