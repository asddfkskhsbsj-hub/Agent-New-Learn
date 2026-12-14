"""OpenAI-compatible providers against a mocked HTTP transport: request shapes per provider,
stream assembly, provider quirks (DeepSeek reasoning echo, Gemini thought signatures),
negotiation, retries, error mapping, and the full agent loop through the router."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

import bosun.llm.openai_compat as oc
from bosun.config import Settings, load_settings
from bosun.core.events import ThinkingEnded, TurnEnded
from bosun.core.messages import validate_history
from bosun.credentials import Credentials
from bosun.llm.base import AuthError, ContextOverflowError, ModelRequest, ProviderError
from bosun.llm.openai_compat import (
    GEMINI_PLACEHOLDER_SIGNATURE,
    OpenAICompatProvider,
    gemini_schema,
    to_chat_messages,
)
from bosun.llm.router import ProviderRouter
from bosun.models import get_model
from bosun.providers import profiles
from bosun.runtime import Runtime

from .conftest import (
    collect,
)

KEY = "sk-test-0123456789abcdefghij"


# ----------------------------------------------------------------------------- helpers


def sse(*chunks: dict[str, Any], done: bool = True) -> bytes:
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
    return (body + ("data: [DONE]\n\n" if done else "")).encode()


def delta(**d: Any) -> dict[str, Any]:
    return {"id": "chatcmpl-1", "model": "m", "choices": [{"index": 0, "delta": d, "finish_reason": None}]}


def finish(reason: str = "stop") -> dict[str, Any]:
    return {"id": "chatcmpl-1", "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}


def usage(prompt: int = 100, completion: int = 20, **extra: Any) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "choices": [],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion, **extra},
    }


def tool_delta(
    index: int, *, id: str | None = None, name: str | None = None, args: str = "", **extra: Any
) -> dict:
    tc: dict[str, Any] = {"index": index, "function": {"arguments": args}}
    if id:
        tc["id"] = id
    if name:
        tc["function"]["name"] = name
    tc.update(extra)
    return delta(tool_calls=[tc])


def text_reply(text: str = "hello") -> bytes:
    return sse(delta(role="assistant", content=text[:3]), delta(content=text[3:]), finish("stop"), usage())


class MockAPI:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[tuple[dict[str, str], dict[str, Any], str]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append((dict(request.headers), json.loads(request.content or b"{}"), str(request.url)))
        r = self.responses.pop(0)
        if isinstance(r, bytes):
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=r)
        status, body, headers = r
        return httpx2.Response(status, json=body, headers=headers)

    def body(self, i: int = -1) -> dict[str, Any]:
        return self.requests[i][1]


def compat(
    name: str, api: MockAPI, settings: Settings | None = None, key: str | None = KEY
) -> OpenAICompatProvider:
    s = settings or Settings()
    return OpenAICompatProvider(profiles(s)[name], s, api_key=key, transport=httpx2.MockTransport(api))


def request(model: str = "gpt-5.4-mini", **kw: Any) -> ModelRequest:
    base: dict[str, Any] = dict(
        model=model,
        system=[
            {"type": "text", "text": "core", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "session", "cache_control": {"type": "ephemeral"}},
        ],
        messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        tools=[
            {
                "name": "read_file",
                "description": "Read",
                "input_schema": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "limit": {"type": "integer", "default": 5}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            }
        ],
        effort="medium",
        context_editing={"edits": [{"type": "clear_tool_uses_20250919"}]},
    )
    base.update(kw)
    return ModelRequest(**base)


async def run(p: OpenAICompatProvider, req: ModelRequest) -> list[Any]:
    return [ev async for ev in p.stream(req)]


def final(events: list[Any]) -> Any:
    return next(e.response for e in events if e.kind == "done")


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oc, "backoff_delay", lambda attempt, retry_after: 0.0)


# ----------------------------------------------------------------------------- request shapes


async def test_openai_request_shape_and_usage():
    api = MockAPI(
        sse(
            delta(content="hel"),
            delta(content="lo"),
            finish("stop"),
            usage(1000, 50, prompt_tokens_details={"cached_tokens": 800}),
        )
    )
    p = compat("openai", api)
    events = await run(p, request())
    headers, body, url = api.requests[0]
    assert url == "https://api.openai.com/v1/chat/completions"
    assert headers["authorization"] == f"Bearer {KEY}"
    assert body["model"] == "gpt-5.4-mini"
    assert body["stream"] is True
    assert body["max_completion_tokens"] == 16_000 and "max_tokens" not in body  # ModelRequest default
    assert body["reasoning_effort"] == "medium"
    assert body["stream_options"] == {"include_usage": True}
    assert body["messages"][0] == {"role": "system", "content": "core\n\nsession"}
    assert body["messages"][1] == {"role": "user", "content": "hi"}
    assert body["tools"][0]["function"]["name"] == "read_file"
    assert body["tools"][0]["function"]["parameters"]["additionalProperties"] is False  # untouched for OpenAI
    # Nothing Anthropic-specific leaks into the request.
    assert (
        not {"thinking", "betas", "cache_control", "context_management", "output_config", "fallbacks"}
        & body.keys()
    )
    resp = final(events)
    assert resp.content == [{"type": "text", "text": "hello"}]
    assert resp.stop_reason == "end_turn"
    assert (resp.usage.input_tokens, resp.usage.cache_read, resp.usage.output_tokens) == (200, 800, 50)
    spec = get_model("gpt-5.4-mini")
    expected = (200 * spec.price_in + 800 * spec.price_in * spec.cache_read_mult + 50 * spec.price_out) / 1e6
    assert resp.usage.cost_usd == pytest.approx(expected)
    assert [e.text for e in events if e.kind == "text"] == ["hel", "lo"]


async def test_deepseek_shape_effort_mapping_and_cache_fields():
    api = MockAPI(text_reply(), text_reply())
    p = compat("deepseek", api)
    events = await run(p, request("deepseek-flash", effort="medium"))
    body = api.body()
    assert api.requests[0][2] == "https://api.deepseek.com/chat/completions"
    assert body["max_tokens"] == 16_000 and "max_completion_tokens" not in body
    assert "reasoning_effort" not in body  # medium = DeepSeek's default
    await run(p, request("deepseek-flash", effort="xhigh"))
    assert api.body()["reasoning_effort"] == "max"
    # DeepSeek reports cache hits in its own fields.
    u = oc._usage({"prompt_tokens": 1000, "completion_tokens": 10, "prompt_cache_hit_tokens": 900}, 0, 0)
    assert (u.input_tokens, u.cache_read) == (100, 900)
    assert final(events).stop_reason == "end_turn"


async def test_structured_output_json_schema_vs_json_mode():
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]}
    api = MockAPI(text_reply('{"x": 1}'), text_reply('{"x": 1}'))
    await run(compat("openai", api), request(output_schema=schema))
    rf = api.body()["response_format"]
    assert (
        rf["type"] == "json_schema" and rf["json_schema"]["schema"] == schema and rf["json_schema"]["strict"]
    )
    await run(compat("deepseek", api), request("deepseek-flash", output_schema=schema))
    body = api.body()
    assert body["response_format"] == {"type": "json_object"}
    system = body["messages"][0]["content"]
    assert (
        "JSON" in system and json.dumps(schema) in system
    )  # DeepSeek requires the word "json" in the prompt


async def test_compaction_requests_forbid_tool_calls():
    api = MockAPI(text_reply("summary"))
    await run(compat("openai", api), request(purpose="compaction"))
    assert api.body()["tool_choice"] == "none"


async def test_extra_body_from_config_is_merged():
    s = Settings.model_validate(
        {"providers": {"deepseek": {"extra_body": {"thinking": {"type": "disabled"}}}}}
    )
    api = MockAPI(text_reply())
    await run(compat("deepseek", api, s), request("deepseek-flash"))
    assert api.body()["thinking"] == {"type": "disabled"}


# ----------------------------------------------------------------------------- stream assembly & quirks


async def test_tool_calls_stream_across_deltas_and_missing_ids_are_synthesized():
    api = MockAPI(
        sse(
            delta(content="Reading."),
            tool_delta(0, id="call_a", name="read_file", args='{"pa'),
            tool_delta(0, args='th": "a.txt"}'),
            tool_delta(1, name="read_file", args='{"path": "b.txt"}'),  # this server forgot the id
            finish("tool_calls"),
            usage(),
        )
    )
    events = await run(compat("openai", api), request())
    resp = final(events)
    calls = [b for b in resp.content if b["type"] == "tool_use"]
    assert [c["input"] for c in calls] == [{"path": "a.txt"}, {"path": "b.txt"}]
    assert calls[0]["id"] == "call_a" and calls[1]["id"].startswith("call_") and calls[1]["id"] != "call_a"
    assert resp.stop_reason == "tool_use"
    assert [e.block["name"] for e in events if e.kind == "tool_start"] == ["read_file", "read_file"]


async def test_deepseek_reasoning_is_shown_stored_and_echoed():
    api = MockAPI(
        sse(
            delta(reasoning_content="Think "),
            delta(reasoning_content="harder."),
            tool_delta(0, id="call_1", name="read_file", args='{"path": "a"}'),
            finish("tool_calls"),
            usage(),
        ),
        text_reply("done"),
    )
    p = compat("deepseek", api)
    events = await run(p, request("deepseek-flash"))
    resp = final(events)
    assert resp.content[0] == {"type": "reasoning", "text": "Think harder.", "provider": "deepseek"}
    assert [e.kind for e in events][:3] == ["thinking_start", "thinking", "thinking"]
    stop = next(e for e in events if e.kind == "block_stop")
    assert stop.block == {"type": "reasoning", "text": "Think harder."}
    history = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "assistant", "content": resp.content},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "data"}]},
    ]
    await run(p, request("deepseek-flash", messages=history))
    sent = api.body()["messages"]
    assistant = next(m for m in sent if m["role"] == "assistant")
    assert assistant["reasoning_content"] == "Think harder."  # required by DeepSeek once tools are present
    assert assistant["tool_calls"][0]["function"] == {"name": "read_file", "arguments": '{"path": "a"}'}
    assert sent[-1] == {"role": "tool", "tool_call_id": "call_1", "content": "data"}


async def test_reasoning_is_not_stored_or_sent_for_providers_that_dont_need_it():
    api = MockAPI(sse(delta(reasoning="r"), delta(content="x"), finish(), usage()))
    resp = final(await run(compat("openrouter", api), request("openrouter/some/model")))
    assert resp.content == [{"type": "text", "text": "x"}]
    assert api.body()["model"] == "some/model"


async def test_gemini_thought_signatures_round_trip_and_schema_is_sanitized():
    sig = {"google": {"thought_signature": "c2lnbmF0dXJl"}}
    api = MockAPI(
        sse(
            tool_delta(0, id="fc_1", name="read_file", args='{"path": "a"}', extra_content=sig),
            tool_delta(1, id="fc_2", name="read_file", args='{"path": "b"}'),
            finish("stop"),  # Gemini says "stop" even when it called tools
            usage(),
        ),
        text_reply(),
    )
    p = compat("gemini", api)
    resp = final(await run(p, request("gemini-3.8-flash")))
    assert api.requests[0][2] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    params = api.body(0)["tools"][0]["function"]["parameters"]
    assert "additionalProperties" not in params and "default" not in params["properties"]["limit"]
    assert resp.stop_reason == "tool_use"
    calls = [b for b in resp.content if b["type"] == "tool_use"]
    assert calls[0]["extra_content"] == sig and "extra_content" not in calls[1]
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": resp.content},
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "fc_1", "content": "A"},
                {"type": "tool_result", "tool_use_id": "fc_2", "content": "B"},
            ],
        },
    ]
    await run(p, request("gemini-3.8-flash", messages=history))
    tool_calls = next(m for m in api.body()["messages"] if m["role"] == "assistant")["tool_calls"]
    assert tool_calls[0]["extra_content"] == sig and "extra_content" not in tool_calls[1]  # echoed exactly


def test_gemini_placeholder_signature_only_for_unsigned_gemini3_history():
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
    ]
    gem = profiles()["gemini"]
    out = to_chat_messages([], history, profile=gem, spec=get_model("gemini-3.8-flash"))
    tc = out[1]["tool_calls"][0]
    assert tc["extra_content"]["google"]["thought_signature"] == GEMINI_PLACEHOLDER_SIGNATURE
    out = to_chat_messages([], history, profile=gem, spec=get_model("gemini-2.5-flash-lite"))
    assert "extra_content" not in out[1]["tool_calls"][0]
    out = to_chat_messages([], history, profile=profiles()["openai"], spec=get_model("gpt-5.4-mini"))
    assert "extra_content" not in out[1]["tool_calls"][0]


def test_gemini_schema_keeps_structure_drops_constraints():
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["a", "b"], "default": "a", "pattern": "x"},
            "n": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "tags": {"type": ["array", "null"], "items": {"type": "string", "format": "uri"}},
            "k": {"const": "fixed"},
        },
        "required": ["mode"],
        "additionalProperties": False,
        "$schema": "http://json-schema.org/draft-07/schema#",
    }
    out = gemini_schema(schema)
    assert out == {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["a", "b"]},
            "n": {"type": "integer", "nullable": True},
            "tags": {"type": "array", "nullable": True, "items": {"type": "string"}},
            "k": {"enum": ["fixed"]},
        },
        "required": ["mode"],
    }


def test_transcript_translation_invariants():
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    sr = {
        "type": "search_result",
        "source": "docs/a.md#L1-L5",
        "title": "A",
        "content": [{"type": "text", "text": "alpha"}],
        "citations": {"enabled": True},
    }
    history = [
        {"role": "user", "content": [{"type": "text", "text": "start"}]},
        {"role": "system", "content": "Plan mode is now active."},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "hmm", "signature": "s"},
                {"type": "text", "text": "Looking."},
                {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "x.png"}},
                {"type": "tool_use", "id": "t2", "name": "knowledge_search", "input": {"query": "a"}},
                {"type": "tool_use", "id": "t3", "name": "bash", "input": {"command": "ls"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [img]},
                {"type": "tool_result", "tool_use_id": "t2", "content": [sr]},
                # t3 never got a result (e.g. an old crash); "zz" answers a call outside the window
                {"type": "tool_result", "tool_use_id": "zz", "content": "late", "is_error": True},
                {"type": "text", "text": "<system-reminder>todo</system-reminder>"},
            ],
        },
    ]
    out = to_chat_messages(
        [{"type": "text", "text": "sys"}],
        history,
        profile=profiles()["openai"],
        spec=get_model("gpt-5.4-mini"),
    )
    roles = [m["role"] for m in out]
    assert roles == ["system", "user", "assistant", "tool", "tool", "tool", "user"]
    assert out[1]["content"] == "start\n\n<system-reminder>\nPlan mode is now active.\n</system-reminder>"
    assert out[2]["content"] == "Looking."  # thinking blocks never leave Anthropic
    assert out[3] == {"role": "tool", "tool_call_id": "t1", "content": "[image attached in the next message]"}
    assert "docs/a.md#L1-L5" in out[4]["content"] and "alpha" in out[4]["content"]
    assert out[5]["tool_call_id"] == "t3" and "no result" in out[5]["content"]
    parts = out[6]["content"]
    assert parts[0]["text"].startswith("Images returned")
    assert parts[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    assert "Error: late" in parts[2]["text"]
    # A text-only model gets a placeholder instead of the image.
    out = to_chat_messages([], history, profile=profiles()["deepseek"], spec=get_model("deepseek-flash"))
    assert "[image omitted]" in next(m for m in out if m.get("tool_call_id") == "t1")["content"]
    assert all(isinstance(m.get("content"), str | None) for m in out)  # plain strings only


# ----------------------------------------------------------------------------- resilience


async def test_rejected_parameter_is_negotiated_off():
    api = MockAPI(
        (
            400,
            {
                "error": {
                    "message": "Unsupported parameter: 'reasoning_effort' is not supported with this model."
                }
            },
            {},
        ),
        text_reply(),
    )
    p = compat("openai", api)
    events = await run(p, request("gpt-unknown-model"))
    assert "reasoning_effort" in api.body(0) and "reasoning_effort" not in api.body(1)
    assert "reasoning_effort" in p.features.disabled
    assert any(e.kind == "retry" for e in events)
    assert final(events).content[0]["text"] == "hello"


async def test_max_tokens_parameter_name_is_switched_not_dropped():
    msg = "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."
    api = MockAPI((400, {"error": {"message": msg}}, {}), text_reply())
    await run(compat("deepseek", api), request("deepseek-flash"))
    assert "max_tokens" in api.body(0) and api.body(1)["max_completion_tokens"] == 16_000


async def test_rate_limit_is_retried_honouring_retry_after():
    api = MockAPI((429, {"error": {"message": "slow down"}}, {"retry-after": "2"}), text_reply())
    events = await run(compat("openai", api), request())
    assert len(api.requests) == 2
    assert any(e.kind == "retry" for e in events)


async def test_mid_stream_error_resets_partial_output_and_retries():
    api = MockAPI(
        sse(
            delta(content="partial"),
            {"error": {"message": "The server is overloaded", "type": "server_error"}},
            done=False,
        ),
        text_reply("complete"),
    )
    events = await run(compat("openai", api), request())
    kinds = [e.kind for e in events]
    assert kinds.index("reset") < kinds.index("done")
    assert final(events).content == [{"type": "text", "text": "complete"}]


async def test_truncated_stream_is_retried_not_executed():
    api = MockAPI(
        sse(tool_delta(0, id="c1", name="write_file", args='{"path": "a", "content": "hal'), done=False),
        text_reply("ok"),
    )
    events = await run(compat("openai", api), request())
    assert len(api.requests) == 2  # the cut-off call was never returned as runnable
    assert final(events).content == [{"type": "text", "text": "ok"}]


async def test_length_finish_maps_to_max_tokens():
    api = MockAPI(sse(tool_delta(0, id="c1", name="read_file", args='{"pa'), finish("length"), usage()))
    resp = final(await run(compat("openai", api), request()))
    assert resp.stop_reason == "max_tokens"
    assert resp.content[0]["input"] == {"__invalid_json_arguments__": '{"pa'}


@pytest.mark.parametrize(
    ("status", "body", "exc", "text"),
    [
        (401, {"error": {"message": "Incorrect API key provided"}}, AuthError, "API key"),
        (
            400,
            [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key."}}],
            AuthError,
            "API key",
        ),
        (
            400,
            {"error": {"message": "This model's maximum context length is 128000 tokens."}},
            ContextOverflowError,
            "context",
        ),
        (402, {"error": {"message": "Insufficient Balance"}}, ProviderError, "balance"),
        (
            429,
            {"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}},
            ProviderError,
            "quota",
        ),
        (404, {"error": {"message": "model not found"}}, ProviderError, "not found"),
    ],
)
async def test_error_mapping(status: int, body: Any, exc: type[Exception], text: str):
    api = MockAPI((status, body, {}))
    with pytest.raises(exc) as info:
        await run(compat("openai", api), request())
    assert text in str(info.value)
    assert len(api.requests) == 1  # none of these is retried


async def test_missing_key_fails_before_any_request():
    api = MockAPI()
    with pytest.raises(AuthError, match="DEEPSEEK_API_KEY"):
        await run(compat("deepseek", api, key=None), request("deepseek-flash"))
    assert api.requests == []


# ----------------------------------------------------------------------------- end to end


async def make_rt(project: Path, api: MockAPI, model: str, env: dict[str, str]) -> Runtime:
    settings_over = {"model": {"name": model}}
    creds = Credentials(environ=env, files=[])

    settings = load_settings(project, settings_over, env=creds.get)
    router = ProviderRouter(settings, creds, http_transport=httpx2.MockTransport(api))
    return await Runtime.create(
        cwd=project, overrides=settings_over, provider=router, start_mcp=False, credentials=creds
    )


async def test_agent_tool_round_trip_with_deepseek(project: Path):
    (project / "a.txt").write_text("line one\nline two\n")
    api = MockAPI(
        sse(
            delta(reasoning_content="I should read it."),
            delta(content="Reading a.txt."),
            tool_delta(0, id="call_0_x", name="read_file", args='{"path": "a.txt"}'),
            finish("tool_calls"),
            usage(500, 30, prompt_cache_hit_tokens=0),
        ),
        sse(delta(content="It has two lines."), finish("stop"), usage(700, 10, prompt_cache_hit_tokens=500)),
    )
    rt = await make_rt(project, api, "deepseek-flash", {"DEEPSEEK_API_KEY": KEY})
    try:
        agent = rt.agent_for(rt.new_session())
        events = await collect(agent.run("how many lines in a.txt?"))
        end = events[-1]
        assert isinstance(end, TurnEnded) and end.text == "It has two lines." and end.tool_calls == 1
        assert any(isinstance(e, ThinkingEnded) and e.kind == "reasoning" for e in events)
        assert validate_history(agent.session.window()) == []
        second = api.body(1)["messages"]
        assert [m["role"] for m in second] == ["system", "user", "assistant", "tool"]
        assert second[2]["reasoning_content"] == "I should read it."
        assert "line one" in second[3]["content"]
        assert "web_search" not in second[0]["content"]  # no Anthropic server tools to advertise
        assert agent.session.totals().cost_usd > 0
    finally:
        await rt.aclose()


async def test_output_limit_mid_tool_call_is_answered_not_run(project: Path):
    api = MockAPI(
        sse(
            tool_delta(0, id="c1", name="write_file", args='{"path": "x.txt", "content": "par'),
            finish("length"),
            usage(),
        ),
        text_reply("I'll write it in smaller pieces."),
    )
    rt = await make_rt(project, api, "gpt-5.4-mini", {"OPENAI_API_KEY": KEY})
    try:
        agent = rt.agent_for(rt.new_session())
        await collect(agent.run("write x.txt"))
        assert not (project / "x.txt").exists()
        tool_msg = next(m for m in api.body(1)["messages"] if m["role"] == "tool")
        assert "output token limit" in tool_msg["content"]
        assert validate_history(agent.session.window()) == []
    finally:
        await rt.aclose()


async def test_router_dispatches_by_model_and_prefix(project: Path):
    api = MockAPI(text_reply(), text_reply(), text_reply())
    env = {"OPENAI_API_KEY": KEY, "OPENROUTER_API_KEY": KEY, "LOCAL_KEY": "local-secret-123"}
    over = {"providers": {"local": {"base_url": "http://127.0.0.1:8000/v1", "api_key_env": "LOCAL_KEY"}}}
    creds = Credentials(environ=env, files=[])

    settings = load_settings(project, over, env=creds.get)
    from bosun.runtime import configure_models

    configure_models(settings)
    router = ProviderRouter(settings, creds, http_transport=httpx2.MockTransport(api))
    try:
        for model in ("gpt-5.4-nano", "openrouter/qwen/qwen3-coder", "local/llama3"):
            await run(router, request(model))  # type: ignore[arg-type]
        assert [r[2] for r in api.requests] == [
            "https://api.openai.com/v1/chat/completions",
            "https://openrouter.ai/api/v1/chat/completions",
            "http://127.0.0.1:8000/v1/chat/completions",
        ]
        assert [r[1]["model"] for r in api.requests] == ["gpt-5.4-nano", "qwen/qwen3-coder", "llama3"]
        assert api.requests[2][0]["authorization"] == "Bearer local-secret-123"
        from bosun.llm.anthropic_provider import AnthropicProvider

        assert isinstance(router.backend("claude-opus-5-5")[0], AnthropicProvider)
        assert router.key_status("deepseek-flash").ok is False
        assert router.key_status("gpt-5.4-mini").source == "environment"
    finally:
        await router.close()


async def test_server_answering_without_streaming() -> None:
    from bosun.llm.openai_compat import OpenAICompatProvider
    from bosun.providers import profiles

    def api(request: httpx2.Request) -> httpx2.Response:
        body = {"choices": [{"message": {"content": "plain"}, "finish_reason": "stop"}], "model": "m"}
        return httpx2.Response(200, json=body)

    s = Settings()
    p = OpenAICompatProvider(profiles(s)["ollama"], s, api_key=None, transport=httpx2.MockTransport(api))
    req = ModelRequest(model="ollama/llama3", system=[], messages=[{"role": "user", "content": "hi"}])
    events = [ev async for ev in p.stream(req)]
    assert events[-1].response is not None and events[-1].response.content == [
        {"type": "text", "text": "plain"}
    ]
    await p.close()


async def test_router_closes_every_backend() -> None:
    from bosun.llm.router import ProviderRouter

    closed: list[str] = []

    class B:
        def __init__(self, name: str, fail: bool) -> None:
            self.name, self.fail = name, fail

        async def close(self) -> None:
            closed.append(self.name)
            if self.fail:
                raise RuntimeError("boom")

    r = ProviderRouter(Settings())
    r._backends = {"a": B("a", True), "b": B("b", False)}
    await r.close()
    assert closed == ["a", "b"]


async def test_413_compacts_and_json_labelled_sse_streams() -> None:
    from bosun.llm.openai_compat import OpenAICompatProvider
    from bosun.providers import profiles

    s = Settings()
    req = ModelRequest(model="ollama/llama3", system=[], messages=[{"role": "user", "content": "hi"}])

    def too_large(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(413, text="<html>Request Entity Too Large</html>")

    p = OpenAICompatProvider(
        profiles(s)["ollama"], s, api_key=None, transport=httpx2.MockTransport(too_large)
    )
    with pytest.raises(ContextOverflowError):
        [ev async for ev in p.stream(req)]
    await p.close()

    def mislabelled(request: httpx2.Request) -> httpx2.Response:
        body = (
            'data: {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n'
        )
        return httpx2.Response(200, headers={"content-type": "application/json"}, content=body.encode())

    p = OpenAICompatProvider(
        profiles(s)["ollama"], s, api_key=None, transport=httpx2.MockTransport(mislabelled)
    )
    events = [ev async for ev in p.stream(req)]
    assert events[-1].response is not None and events[-1].response.content == [{"type": "text", "text": "ok"}]
    await p.close()
