"""OpenAI-compatible Chat Completions provider: OpenAI, Gemini, DeepSeek, OpenRouter, Ollama, vLLM...

The transcript stays in the Messages API format everywhere else in rein; this
module translates it on the way out (pure functions, unit-tested) and builds
Messages-style content blocks from the streamed chunks on the way back. What it
owns beyond translation:

* **provider quirks**, declared in :class:`rein.providers.ProviderProfile`:
  DeepSeek needs ``reasoning_content`` sent back on assistant turns once tools are
  in play; Gemini needs each tool call's ``extra_content`` (thought signature)
  sent back unchanged; OpenAI wants ``max_completion_tokens``;
* **parameter negotiation**: a 400 that names a parameter we sent
  (``reasoning_effort``, ``stream_options``, ``response_format``...) switches that
  parameter off for the session and re-sends, so a model or gateway with a
  narrower surface degrades instead of failing every turn;
* **retries** for 408/409/429/5xx, connection errors and mid-stream error
  events, with ``retry-after`` honoured and a ``reset`` event when output had
  already streamed.

Anthropic-only features (server-side compaction, context editing, web tools,
citations, refusal fallbacks) simply don't apply: the agent falls back to
client-side compaction, and knowledge-base results are sent as text with
their source locations so the model can still cite them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx2

from rein import __version__
from rein.config import Settings, expand_env
from rein.core.messages import Block, Message, blocks, estimate_tokens
from rein.llm.base import (
    AuthError,
    ContextOverflowError,
    ModelRequest,
    ModelResponse,
    ProviderError,
    StreamEvent,
    TokenUsage,
    backoff_delay,
    parse_retry_after,
)
from rein.models import ModelSpec, get_model
from rein.providers import ProviderProfile

log = logging.getLogger(__name__)

Lookup = Callable[[str], "str | None"]

# Gemini 3 rejects tool calls without a thought signature; history produced by another
# model has none. Google documents this placeholder for exactly that case.
GEMINI_PLACEHOLDER_SIGNATURE = "skip_thought_signature_validator"

_OVERFLOW = (
    "context_length_exceeded",
    "maximum context length",
    "context length",
    "context window",
    "prompt is too long",
    "too many tokens",
    "input is too long",
    "exceeds the maximum number of tokens",
    "reduce the length",
)
_SAFE_ID = re.compile(r"[^A-Za-z0-9_\-]")


# ============================================================================ translation


def _system_text(system: list[Block]) -> str:
    return "\n\n".join(b.get("text", "") for b in system if b.get("type") == "text" and b.get("text"))


def render_search_results(items: list[Block]) -> str:
    """Knowledge-base ``search_result`` blocks as text the model can cite by source."""
    out = []
    for i, sr in enumerate(items, 1):
        body = "\n\n".join(
            c.get("text", "") for c in sr.get("content") or [] if isinstance(c, dict) and c.get("text")
        )
        title = sr.get("title") or ""
        out.append(f"[{i}] source: {sr.get('source', '?')}" + (f" — {title}" if title else "") + f"\n{body}")
    return (
        "\n\n".join(out) + "\n\n(Cite what you use by its source, e.g. [docs/runbook.md#L3-L12].)"
        if out
        else "(no results)"
    )


def _image_part(b: Block, vision: bool, note: str) -> dict[str, Any]:
    src = b.get("source") or {}
    if vision:
        if src.get("type") == "base64":
            url = f"data:{src.get('media_type', 'image/png')};base64,{src.get('data', '')}"
            return {"type": "image_url", "image_url": {"url": url}}
        if src.get("type") == "url" and src.get("url"):
            return {"type": "image_url", "image_url": {"url": src["url"]}}
    return {"type": "text", "text": f"[image omitted: {note}]"}


def _user_part(b: Block, vision: bool) -> dict[str, Any] | None:
    t = b.get("type")
    if t == "text":
        return {"type": "text", "text": b["text"]} if b.get("text") else None
    if t == "image":
        return _image_part(b, vision, "this model does not accept images")
    if t == "search_result":
        return {"type": "text", "text": render_search_results([b])}
    if t == "document":
        src = b.get("source") or {}
        if src.get("type") == "text" and src.get("data"):
            return {"type": "text", "text": str(src["data"])}
        return {"type": "text", "text": "[document omitted: not supported by this provider]"}
    return None


def _tool_result_text(b: Block, vision: bool) -> tuple[str, list[dict[str, Any]]]:
    """Text for a ``tool`` message plus any images, which must travel in a user message."""
    content = b.get("content")
    images: list[dict[str, Any]] = []
    if isinstance(content, str):
        text = content
    else:
        parts: list[str] = []
        results = [c for c in content or [] if isinstance(c, dict) and c.get("type") == "search_result"]
        if results:
            parts.append(render_search_results(results))
        for c in content or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and c.get("text"):
                parts.append(c["text"])
            elif c.get("type") == "image":
                images.append(_image_part(c, vision, "this model does not accept images"))
                parts.append("[image attached in the next message]" if vision else "[image omitted]")
            elif c.get("type") == "document":
                p = _user_part(c, vision)
                if p:
                    parts.append(p["text"])
        text = "\n".join(parts)
    text = text or "(no output)"
    if b.get("is_error"):
        text = "Error: " + text
    return text, images


def _assistant_text(content: list[Block]) -> str:
    parts: list[str] = []
    for b in content:
        t = b.get("type")
        if t == "text" and b.get("text"):
            parts.append(b["text"])
        elif t == "compaction" and b.get("content"):  # an Anthropic server-side summary
            parts.append(f"Summary of the earlier conversation:\n{b['content']}")
        elif t == "server_tool_use":
            inp = b.get("input") or {}
            parts.append(f"({b.get('name')}: {inp.get('query') or inp.get('url') or ''})")
    return "\n\n".join(parts)


def _simplify(parts: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """Plain string content when every part is text (accepted by every compatible server)."""
    if all(p.get("type") == "text" for p in parts):
        return "\n\n".join(p["text"] for p in parts)
    return parts


def to_chat_messages(
    system: list[Block],
    messages: list[Message],
    *,
    profile: ProviderProfile,
    spec: ModelSpec,
    system_suffix: str = "",
) -> list[dict[str, Any]]:
    """The request-time view of a Messages-API transcript as Chat Completions messages.

    Invariants the output keeps (each one is a 400 on some provider otherwise):
    every assistant ``tool_calls`` entry is answered by a ``tool`` message right
    after it; ``tool`` messages never answer unknown calls; mid-conversation
    ``system`` messages become ``<system-reminder>`` text in the adjacent user
    turn; consecutive user content is merged into one message.
    """
    out: list[dict[str, Any]] = []
    sys_text = _system_text(system)
    if system_suffix:
        sys_text = f"{sys_text}\n\n{system_suffix}" if sys_text else system_suffix
    if sys_text:
        out.append({"role": "system", "content": sys_text})
    vision = spec.vision
    gemini3 = profile.thought_signatures and not spec.id.split("/")[-1].startswith(("gemini-1", "gemini-2"))
    open_calls: list[str] = []
    pending: list[dict[str, Any]] = []

    def flush_user() -> None:
        if pending:
            out.append({"role": "user", "content": _simplify(list(pending))})
            pending.clear()

    def close_calls() -> None:
        for cid in open_calls:
            out.append(
                {"role": "tool", "tool_call_id": cid, "content": "(no result was recorded for this call)"}
            )
        open_calls.clear()

    for m in messages:
        role = m.get("role")
        content = blocks(m)
        if role == "assistant":
            flush_user()
            close_calls()
            text = _assistant_text(content)
            calls = [b for b in content if b.get("type") == "tool_use"]
            if not text and not calls:
                continue  # e.g. only thinking blocks from an Anthropic turn
            msg: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                tool_calls = []
                for n, c in enumerate(calls):
                    tc: dict[str, Any] = {
                        "id": c["id"],
                        "type": "function",
                        "function": {
                            "name": c.get("name", ""),
                            "arguments": json.dumps(c.get("input") or {}, ensure_ascii=False),
                        },
                    }
                    if profile.thought_signatures:
                        if c.get("extra_content"):
                            tc["extra_content"] = c["extra_content"]
                        elif gemini3 and n == 0 and not any(x.get("extra_content") for x in calls):
                            tc["extra_content"] = {
                                "google": {"thought_signature": GEMINI_PLACEHOLDER_SIGNATURE}
                            }
                    tool_calls.append(tc)
                msg["tool_calls"] = tool_calls
                open_calls[:] = [c["id"] for c in calls]
            if profile.echo_reasoning:
                msg["reasoning_content"] = "".join(
                    b.get("text", "") for b in content if b.get("type") == "reasoning"
                )
            out.append(msg)
        elif role == "user":
            images: list[dict[str, Any]] = []
            rest: list[dict[str, Any]] = []
            for b in content:
                if b.get("type") == "tool_result":
                    text, imgs = _tool_result_text(b, vision)
                    cid = b.get("tool_use_id")
                    if cid in open_calls:
                        out.append({"role": "tool", "tool_call_id": cid, "content": text})
                        open_calls.remove(cid)
                    else:  # a result whose call isn't in this request's view: keep it as text
                        rest.append({"type": "text", "text": f"[result of an earlier tool call]\n{text}"})
                    images += imgs
                elif (part := _user_part(b, vision)) is not None:
                    rest.append(part)
            if images or rest:
                close_calls()
            if images:
                pending.append({"type": "text", "text": "Images returned by the tool calls above:"})
                pending.extend(images)
            pending.extend(rest)
        elif role == "system":
            raw = m.get("content")
            text = raw if isinstance(raw, str) else "".join(x.get("text", "") for x in raw or [])
            if text:
                close_calls()
                pending.append({"type": "text", "text": f"<system-reminder>\n{text}\n</system-reminder>"})
    flush_user()
    close_calls()
    return out


_GEMINI_KEYS = {
    "type",
    "description",
    "nullable",
    "enum",
    "items",
    "properties",
    "required",
    "anyOf",
    "minItems",
    "maxItems",
    "minimum",
    "maximum",
}
_GEMINI_FORMATS = {"date-time", "enum", "int32", "int64", "float", "double"}


def gemini_schema(node: Any) -> Any:
    """Reduce a JSON schema to the subset Gemini function declarations accept.

    Only constraints are dropped (``default``, ``additionalProperties``, ``pattern``,
    unsupported ``format`` values...), never structure, so arguments stay valid.
    """
    if isinstance(node, list):
        return [gemini_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: gemini_schema(pv) for pk, pv in v.items()}
        elif k in ("items", "anyOf"):
            out[k] = gemini_schema(v)
        elif k == "type" and isinstance(v, list):
            non_null = [t for t in v if t != "null"]
            out["type"] = non_null[0] if non_null else "string"
            if "null" in v:
                out["nullable"] = True
        elif k == "const":
            out["enum"] = [v]
        elif k == "format":
            if v in _GEMINI_FORMATS:
                out[k] = v
        elif k == "enum":
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                out[k] = v
        elif k in _GEMINI_KEYS:
            out[k] = v
    if "anyOf" in out:  # drop a bare {"type": "null"} branch; Gemini expresses it with nullable
        branches = [b for b in out["anyOf"] if b != {"type": "null"}]
        if len(branches) < len(out["anyOf"]):
            out["nullable"] = True
        out["anyOf"] = branches
        if len(branches) == 1:
            merged = {**branches[0], **{k: v for k, v in out.items() if k != "anyOf"}}
            return merged
    return out


def to_chat_tools(defs: list[dict[str, Any]], profile: ProviderProfile) -> list[dict[str, Any]]:
    out = []
    for d in defs:
        params = d.get("input_schema") or {"type": "object", "properties": {}}
        if profile.thought_signatures:  # Gemini
            params = gemini_schema(params)
        out.append(
            {
                "type": "function",
                "function": {
                    "name": d["name"],
                    "description": d.get("description", ""),
                    "parameters": params,
                },
            }
        )
    return out


# ============================================================================ streaming


@dataclass
class CompatFeatures:
    """Request parameters that can each be switched off once, after a 400 names them."""

    reasoning_effort: bool = True
    stream_usage: bool = True
    json_schema: bool = True
    json_object: bool = True
    tool_choice: bool = True
    max_tokens: bool = True
    disabled: dict[str, str] = field(default_factory=dict)
    # Anthropic-only features the core asks about; never available here.
    compaction: bool = False
    message_effort: bool = False

    def disable(self, name: str, reason: str) -> bool:
        if not getattr(self, name, False):
            return False
        setattr(self, name, False)
        self.disabled[name] = reason
        return True


_PARAM_SIGNATURES: list[tuple[str, tuple[str, ...]]] = [
    ("reasoning_effort", ("reasoning_effort", "reasoning effort", "thinking_level", "thinking level")),
    ("stream_usage", ("stream_options", "include_usage")),
    ("json_schema", ("json_schema",)),
    ("json_object", ("response_format", "json_object")),
    ("tool_choice", ("tool_choice",)),
    ("max_tokens", ("max_tokens", "max_completion_tokens", "max_output_tokens")),
]


class _HTTPStatus(Exception):
    def __init__(self, status: int, body: Any, headers: Any) -> None:
        super().__init__(f"HTTP {status}")
        self.status, self.body, self.headers = status, body, headers


class _StreamError(Exception):
    """An error event inside a 200 stream."""

    def __init__(self, body: Any) -> None:
        super().__init__("stream error")
        self.body = body


def _error_parts(body: Any) -> tuple[str, str]:
    """(message, code-or-type) from the usual error shapes, including Gemini's list wrapper."""
    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict):
            msg = str(err.get("message") or err.get("msg") or json.dumps(err)[:500])
            code = str(err.get("code") or err.get("type") or err.get("status") or "")
            return msg, code
        if isinstance(err, str):
            return err, ""
    return (str(body)[:500] if body else ""), ""


@dataclass
class _Call:
    index: int
    id: str = ""
    name: str = ""
    args: list[str] = field(default_factory=list)
    extra: dict[str, Any] | None = None
    announced: bool = False


class _Assembler:
    """Turns streamed chunks into rein stream events and, at the end, content blocks."""

    def __init__(self) -> None:
        self.reasoning: list[str] = []
        self.reasoning_open = False
        self.reasoning_closed = False
        self.text: list[str] = []
        self.refusal: list[str] = []
        self.calls: dict[int, _Call] = {}
        self.finish: str | None = None
        self.usage: dict[str, Any] | None = None
        self.model: str | None = None
        self.request_id: str | None = None
        self.saw_done = False

    @property
    def complete(self) -> bool:
        """A finish_reason or [DONE] arrived: the response wasn't cut off mid-stream."""
        return self.saw_done or self.finish is not None

    def _close_reasoning(self) -> Iterator[StreamEvent]:
        if self.reasoning_open and not self.reasoning_closed:
            self.reasoning_closed = True
            yield StreamEvent(
                "block_stop", index=0, block={"type": "reasoning", "text": "".join(self.reasoning)}
            )

    def _call_for(self, tc: dict[str, Any]) -> _Call:
        idx = tc.get("index")
        if isinstance(idx, int):
            return self.calls.setdefault(idx, _Call(idx))
        # No index (some servers send whole calls per delta): match by id, else a new call.
        cid = tc.get("id")
        for c in self.calls.values():
            if cid and c.id == cid:
                return c
        if not cid and self.calls:
            return self.calls[max(self.calls)]
        n = max(self.calls, default=-1) + 1
        return self.calls.setdefault(n, _Call(n))

    def feed(self, chunk: dict[str, Any]) -> Iterator[StreamEvent]:
        if chunk.get("usage"):
            self.usage = chunk["usage"]
        if chunk.get("model"):
            self.model = str(chunk["model"])
        if chunk.get("id") and not self.request_id:
            self.request_id = str(chunk["id"])
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or choice.get("message") or {}
            r = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(r, str) and r:
                # Keep all of it (DeepSeek must get the exact text back); only the first
                # stretch is shown live, so a late burst doesn't reopen a closed panel.
                self.reasoning.append(r)
                if not self.reasoning_closed:
                    if not self.reasoning_open:
                        self.reasoning_open = True
                        yield StreamEvent("thinking_start", index=0)
                    yield StreamEvent("thinking", text=r, index=0)
            c = delta.get("content")
            if isinstance(c, str) and c:
                yield from self._close_reasoning()
                self.text.append(c)
                yield StreamEvent("text", text=c)
            if isinstance(delta.get("refusal"), str) and delta["refusal"]:
                self.refusal.append(delta["refusal"])
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                yield from self._close_reasoning()
                call = self._call_for(tc)
                if tc.get("id") and not call.id:
                    call.id = str(tc["id"])
                fn = tc.get("function") or {}
                if fn.get("name") and not call.name:
                    call.name = str(fn["name"])
                if isinstance(fn.get("arguments"), str):
                    call.args.append(fn["arguments"])
                elif isinstance(fn.get("arguments"), dict):  # a few servers send parsed objects
                    call.args.append(json.dumps(fn["arguments"]))
                if isinstance(tc.get("extra_content"), dict):
                    call.extra = {**(call.extra or {}), **tc["extra_content"]}
                if call.name and not call.announced:
                    call.announced = True
                    if not call.id:
                        call.id = _new_call_id()
                    yield StreamEvent(
                        "tool_start", index=1 + call.index, block={"id": call.id, "name": call.name}
                    )
            if choice.get("finish_reason"):
                self.finish = str(choice["finish_reason"])

    def content(self, profile: ProviderProfile) -> list[Block]:
        out: list[Block] = []
        reasoning = "".join(self.reasoning)
        if reasoning and profile.echo_reasoning:
            out.append({"type": "reasoning", "text": reasoning, "provider": profile.name})
        text = "".join(self.text)
        if text:
            out.append({"type": "text", "text": text})
        seen: set[str] = set()
        for call in sorted(self.calls.values(), key=lambda c: c.index):
            if not call.name:
                continue
            cid = _SAFE_ID.sub("_", call.id)[:64] if call.id else ""
            if not cid or cid in seen:  # missing or duplicate ids would break result matching
                cid = _new_call_id()
            seen.add(cid)
            block: Block = {
                "type": "tool_use",
                "id": cid,
                "name": call.name,
                "input": _parse_args("".join(call.args)),
            }
            if call.extra and profile.thought_signatures:
                block["extra_content"] = call.extra
            out.append(block)
        return out


def _new_call_id() -> str:
    return f"call_{uuid.uuid4().hex[:24]}"


def _parse_args(raw: str) -> dict[str, Any]:
    raw = raw.strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        # Truncated by the output limit (the loop won't run it) or malformed: keep the text
        # so the model sees exactly what it sent when validation fails.
        return {"__invalid_json_arguments__": raw[:4000]}
    return value if isinstance(value, dict) else {"__non_object_arguments__": value}


def _usage(u: dict[str, Any] | None, fallback_in: int, fallback_out: int) -> TokenUsage:
    if not u:
        return TokenUsage(input_tokens=fallback_in, output_tokens=fallback_out)
    prompt = int(u.get("prompt_tokens") or 0)
    completion = int(u.get("completion_tokens") or 0)
    cached = u.get("prompt_cache_hit_tokens")  # DeepSeek
    if cached is None:
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
    cached = max(0, min(int(cached or 0), prompt))
    return TokenUsage(input_tokens=prompt - cached, output_tokens=completion, cache_read=cached)


class OpenAICompatProvider:
    def __init__(
        self,
        profile: ProviderProfile,
        settings: Settings,
        *,
        api_key: str | None,
        lookup: Lookup | None = None,
        client: httpx2.AsyncClient | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.profile = profile
        self.settings = settings
        self.api_key = api_key
        self.lookup = lookup
        self.features = CompatFeatures()
        self.max_tokens_param: str = profile.max_tokens_param
        self._switched_param = False
        self._client = client
        self._transport = transport

    @property
    def client(self) -> httpx2.AsyncClient:
        if self._client is None:
            timeout = self.profile.timeout_s or self.settings.api.timeout_s
            self._client = httpx2.AsyncClient(
                timeout=httpx2.Timeout(timeout, connect=20.0), transport=self._transport
            )
        return self._client

    @property
    def url(self) -> str:
        if not self.profile.base_url:
            raise ProviderError(
                f"Provider {self.profile.name!r} has no base_url; set it under [providers.{self.profile.name}]."
            )
        return self.profile.base_url.rstrip("/") + "/chat/completions"

    def _headers(self) -> dict[str, str]:
        h = {"User-Agent": f"rein/{__version__}", "Accept": "text/event-stream"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        for k, v in self.profile.headers.items():
            h[k] = expand_env(str(v), self.lookup)
        return h

    def api_model(self, model: str) -> str:
        return model.removeprefix(f"{self.profile.name}/")

    # ------------------------------------------------------------------ request

    def build_body(self, req: ModelRequest) -> tuple[dict[str, Any], set[str]]:
        spec = get_model(req.model)
        f, p = self.features, self.profile
        used: set[str] = set()
        suffix = ""
        response_format: dict[str, Any] | None = None
        if req.output_schema is not None:
            if p.json_schema and f.json_schema:
                response_format = {
                    "type": "json_schema",
                    "json_schema": {"name": "result", "schema": req.output_schema, "strict": True},
                }
                used.add("json_schema")
            else:
                if f.json_object:
                    response_format = {"type": "json_object"}
                    used.add("json_object")
                suffix = (
                    "Respond with a single JSON object and nothing else (no prose, no code fences). It must "
                    "match this JSON schema:\n" + json.dumps(req.output_schema, ensure_ascii=False)
                )
        body: dict[str, Any] = {
            "model": self.api_model(req.model),
            "messages": to_chat_messages(
                req.system, req.messages, profile=p, spec=spec, system_suffix=suffix
            ),
            "stream": True,
        }
        if f.max_tokens:
            body[self.max_tokens_param] = min(req.max_tokens, spec.max_output)
            used.add("max_tokens")
        if p.stream_usage and f.stream_usage:
            body["stream_options"] = {"include_usage": True}
            used.add("stream_usage")
        if req.tools:
            body["tools"] = to_chat_tools(req.tools, p)
            if req.purpose == "compaction" and f.tool_choice:
                body["tool_choice"] = "none"  # summarize; don't start another tool round
                used.add("tool_choice")
        if spec.reasoning and f.reasoning_effort and p.effort_map and req.effort:
            if value := p.effort_map.get(req.effort):
                body["reasoning_effort"] = value
                used.add("reasoning_effort")
        if response_format is not None:
            body["response_format"] = response_format
        if p.extra_body:
            body = _deep_merge(body, dict(p.extra_body))
        return body, used

    # ------------------------------------------------------------------ errors

    def _negotiate(self, msg: str, used: set[str]) -> str | None:
        low = msg.lower()
        if (
            "max_tokens" in used
            and "max_completion_tokens" in low
            and "max_tokens" in low
            and not self._switched_param
        ):
            # "Use 'max_completion_tokens' instead" (or the reverse): switch the name, keep the limit.
            self._switched_param = True
            self.max_tokens_param = (
                "max_completion_tokens" if self.max_tokens_param == "max_tokens" else "max_tokens"
            )
            return "max_tokens parameter name"
        for name, sigs in _PARAM_SIGNATURES:
            # A rejected json_schema falls back to JSON mode (json_object) on the next build.
            if name in used and any(s in low for s in sigs) and self.features.disable(name, msg[:300]):
                return name
        return None

    def _raise_for(self, status: int, body: Any, model: str) -> None:
        msg, code = _error_parts(body)
        label = self.profile.label
        low = msg.lower()
        # Gemini answers a bad key with 400 "API key not valid"; most others use 401.
        if status == 401 or (status in (400, 403) and ("api key" in low or "api_key" in low)):
            raise AuthError(f"{label} rejected the API key: {msg}", status=status)
        if status == 403:
            raise ProviderError(f"{label}: permission denied: {msg}", status=status)
        if status == 402 or "insufficient balance" in msg.lower():
            raise ProviderError(f"{label}: insufficient account balance: {msg}", status=status)
        if status == 404:
            raise ProviderError(f"{label}: not found: {msg} (model {model!r}?)", status=status)
        if status == 413 or (status in (400, 422) and any(s in low for s in _OVERFLOW)):
            raise ContextOverflowError(f"{label}: {msg}", status=status)
        raise ProviderError(
            f"{label} rejected the request: {msg}" + (f" ({code})" if code else ""), status=status
        )

    @staticmethod
    def _retryable(status: int, body: Any) -> bool:
        msg, code = _error_parts(body)
        if status == 429:
            return "insufficient_quota" not in (code + msg).lower()  # exhausted quota won't recover
        return status in (408, 409, 425, 500, 502, 503, 504, 520, 522, 524, 529)

    # ------------------------------------------------------------------ stream

    async def stream(self, req: ModelRequest) -> AsyncIterator[StreamEvent]:
        if self.profile.needs_key and not self.api_key:
            names = " or ".join(self.profile.key_envs)
            raise AuthError(
                f"No API key for {self.profile.label}: set {names} in the environment, in the project's .env "
                f"or in ~/.rein/.env (`rein keys set {self.profile.name}` stores it there)."
            )
        attempt = renegotiations = 0
        max_retries = (
            self.profile.max_retries
            if self.profile.max_retries is not None
            else self.settings.api.max_retries
        )
        while True:
            body, used = self.build_body(req)
            asm = _Assembler()
            emitted = False
            t0 = time.monotonic()
            try:
                async with self.client.stream("POST", self.url, json=body, headers=self._headers()) as resp:
                    if resp.status_code >= 400:
                        raw = await resp.aread()
                        raise _HTTPStatus(resp.status_code, _loads(raw), resp.headers)
                    asm.request_id = resp.headers.get("x-request-id") or resp.headers.get("request-id")
                    ctype = resp.headers.get("content-type", "")
                    if "json" in ctype and "event-stream" not in ctype:
                        # A server that ignores "stream": true and answers with one JSON object (or one
                        # that labels its event stream as JSON).
                        raw = await resp.aread()
                        events = (
                            _sse_events(raw.decode("utf-8", "replace").splitlines(), asm)
                            if raw.lstrip().startswith(b"data:")
                            else _whole_response_events(_loads(raw), asm)
                        )
                        for ev in events:
                            emitted = emitted or ev.kind in (
                                "text",
                                "thinking",
                                "thinking_start",
                                "tool_start",
                            )
                            yield ev
                    else:
                        async for ev in self._events(resp, asm):
                            emitted = emitted or ev.kind in (
                                "text",
                                "thinking",
                                "thinking_start",
                                "tool_start",
                            )
                            yield ev
                if not asm.complete:
                    # The connection ended without finish_reason or [DONE]: tool input may be cut
                    # off mid-JSON. Never hand that to the executor; retry like a dropped connection.
                    raise httpx2.RemoteProtocolError("stream ended before the response was complete")
                for ev in asm._close_reasoning():
                    yield ev
                yield StreamEvent("done", response=self._response(asm, req, body, time.monotonic() - t0))
                return
            except _HTTPStatus as e:
                msg, _ = _error_parts(e.body)
                if e.status in (400, 422) and renegotiations < 8 and (name := self._negotiate(msg, used)):
                    renegotiations += 1
                    log.warning("%s rejected %s; continuing without it: %s", self.profile.name, name, msg)
                    if emitted:
                        yield StreamEvent("reset", text=f"retrying without {name}")
                    yield StreamEvent(
                        "retry", text=f"{self.profile.label} rejected '{name}'; continuing without it"
                    )
                    continue
                if not self._retryable(e.status, e.body) or attempt >= max_retries:
                    self._raise_for(e.status, e.body, req.model)
                attempt += 1
                delay = backoff_delay(attempt, parse_retry_after(e.headers))
                reason = f"HTTP {e.status}"
            except _StreamError as e:
                msg, code = _error_parts(e.body)
                low = (msg + code).lower()
                transient = any(
                    s in low for s in ("overload", "unavailable", "timeout", "internal", "rate", "busy")
                )
                if not transient or attempt >= max_retries:
                    raise ProviderError(
                        f"{self.profile.label} stream error: {msg}", retryable=transient
                    ) from e
                attempt += 1
                delay, reason = backoff_delay(attempt, None), "stream error"
            except (httpx2.TransportError, httpx2.DecodingError) as e:  # reset, DNS, timeouts, bad gzip
                if attempt >= max_retries:
                    raise ProviderError(
                        f"{self.profile.label}: connection error: {type(e).__name__}: {e}", retryable=True
                    ) from e
                attempt += 1
                delay, reason = backoff_delay(attempt, None), "connection error"
            log.warning("%s: retrying (%s) in %.1fs, attempt %d", self.profile.name, reason, delay, attempt)
            if emitted:
                yield StreamEvent("reset", text=reason)
            yield StreamEvent("retry", text=f"{reason}; retrying", delay=delay)
            await asyncio.sleep(delay)

    async def _events(self, resp: httpx2.Response, asm: _Assembler) -> AsyncIterator[StreamEvent]:
        async for line in resp.aiter_lines():
            if _sse_line(line, asm) is _DONE:
                break
            for ev in _sse_chunk_events(line, asm):
                yield ev

    def _response(
        self, asm: _Assembler, req: ModelRequest, body: dict[str, Any], latency: float
    ) -> ModelResponse:
        spec = get_model(req.model)
        content = asm.content(self.profile)
        has_calls = any(b.get("type") == "tool_use" for b in content)
        refusal = "".join(asm.refusal)
        stop_details = None
        if asm.finish == "length":
            stop = "max_tokens"
        elif asm.finish == "content_filter" or (refusal and not content):
            stop = "refusal"
            stop_details = {"category": "content_filter", "explanation": refusal or None}
        elif has_calls:
            stop = "tool_use"  # Gemini reports "stop" even when it called tools
        else:
            stop = "end_turn"
        est_in = estimate_tokens(body.get("messages")) + estimate_tokens(body.get("tools"))
        usage = _usage(asm.usage, est_in, estimate_tokens(content))
        usage.cost_usd = spec.cost(
            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, cache_read=usage.cache_read
        )
        return ModelResponse(
            content=content,
            stop_reason=stop,
            model=asm.model or self.api_model(req.model),
            usage=usage,
            context=TokenUsage(
                usage.input_tokens, usage.output_tokens, usage.cache_read, 0, 0, usage.cost_usd
            ),
            stop_details=stop_details,
            request_id=asm.request_id,
            latency_s=latency,
        )

    async def count_tokens(self, req: ModelRequest) -> int | None:
        return None  # no token-counting endpoint in the Chat Completions API

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


_DONE = object()


def _sse_line(line: str, asm: _Assembler) -> object | None:
    """``_DONE`` for the terminating ``data: [DONE]`` line (and records it), else None."""
    if line.startswith("data:") and line[5:].strip() == "[DONE]":
        asm.saw_done = True
        return _DONE
    return None


def _sse_chunk_events(line: str, asm: _Assembler) -> Iterator[StreamEvent]:
    """Events for one SSE line; blank separators, comments and other fields yield nothing."""
    if not line.startswith("data:"):
        return
    data = line[5:].strip()
    try:
        chunk = json.loads(data)
    except ValueError:
        log.debug("skipping unparseable stream line: %.200s", data)
        return
    if isinstance(chunk, list):  # Gemini can wrap error payloads in a list
        chunk = chunk[0] if chunk else {}
    if not isinstance(chunk, dict):
        return
    if chunk.get("error"):
        raise _StreamError(chunk)
    yield from asm.feed(chunk)


def _sse_events(lines: list[str], asm: _Assembler) -> Iterator[StreamEvent]:
    for line in lines:
        if _sse_line(line, asm) is _DONE:
            return
        yield from _sse_chunk_events(line, asm)


def _whole_response_events(whole: Any, asm: _Assembler) -> Iterator[StreamEvent]:
    if isinstance(whole, dict) and whole.get("error"):
        raise _StreamError(whole)
    if not isinstance(whole, dict) or not whole.get("choices"):
        raise httpx2.RemoteProtocolError("unexpected non-streaming response")
    yield from asm.feed(whole)
    asm.saw_done = True


def _loads(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")[:2000]


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out
