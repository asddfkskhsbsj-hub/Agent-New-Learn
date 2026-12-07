"""Anthropic Messages API provider.

Builds on the SDK's streaming helper (``client.beta.messages.stream``), which
accumulates text, tool-input JSON, citations, thinking signatures, compaction
and fallback blocks. On top of it this module owns the parts a harness must
decide for itself:

* request shape per model (adaptive thinking + explicit effort, progress-update
  display, preserved-thinking binding, refusal fallbacks, context editing,
  on-demand compaction, prompt-cache breakpoints, eager tool-input streaming);
* a retry policy that can tell the UI to discard partially streamed output;
* **feature negotiation**: if the API (or a proxy in front of it) rejects a beta
  feature with a 400 that names it, that feature is switched off for the session
  and the request is re-sent, instead of failing the user's turn.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import random
import sys
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from rein.config import Settings
from rein.core.messages import Block, Message, blocks, serialize_sdk_blocks, text_block
from rein.llm.base import (
    AuthError,
    ContextOverflowError,
    ModelRequest,
    ModelResponse,
    ProviderError,
    StreamEvent,
    TokenUsage,
)
from rein.models import ModelSpec, get_model, normalize_effort

if TYPE_CHECKING:
    import anthropic
    from anthropic import AsyncAnthropic

    from rein.credentials import Credentials
    from rein.providers import ProviderProfile

log = logging.getLogger(__name__)

# The SDK takes about a second to import: it is loaded on first use, or ahead of time by prewarm().
_prewarm: threading.Thread | None = None


def prewarm() -> None:
    """Import the SDK on a background thread. Call it while the user is typing, not during startup:
    the import holds the GIL, so it would only slow the rest of startup down."""
    global _prewarm
    if _prewarm is None and "anthropic" not in sys.modules:
        _prewarm = threading.Thread(
            target=importlib.import_module, args=("anthropic",), daemon=True, name="rein-sdk-import"
        )
        _prewarm.start()


def _sdk() -> Any:
    if _prewarm is not None:
        _prewarm.join()  # never import the package from two threads at once
    import anthropic

    return anthropic


BETA_FALLBACKS = "server-side-fallback-2026-07-01"
BETA_DISPLAY_UPDATES = "thinking-display-updates-2026-08-18"
BETA_BLOCK_BINDING = "thinking-binding-controls-2026-08-01"
BETA_CONTEXT_EDITING = "context-management-2025-06-27"
BETA_COMPACTION = "compact-2026-09-04"
BETA_MESSAGE_EFFORT = "mid-conversation-output-config-2026-07-01"


@dataclass
class Features:
    """Per-process feature switches; each one can be disabled at most once."""

    fallbacks: bool = True
    display: bool = True
    display_updates: bool = True
    block_binding: bool = True
    context_editing: bool = True
    compaction: bool = True
    message_effort: bool = True
    eager_streaming: bool = True
    system_messages: bool = True
    web_tools: bool = True
    auto_cache: bool = True
    # Request shapes an unknown or older model may reject; negotiated off instead of failing.
    thinking: bool = True
    effort: bool = True
    strip_thinking: bool = False  # emergency recovery after a prefix-check 400
    disabled: dict[str, str] = field(default_factory=dict)

    def disable(self, name: str, reason: str) -> bool:
        if not getattr(self, name, False):
            return False
        setattr(self, name, False)
        self.disabled[name] = reason
        return True


# Substrings of a 400 message that identify a feature we actually sent. Only
# features used in the failing request are considered (avoids false matches);
# more specific signatures come first.
_FEATURE_SIGNATURES: list[tuple[str, tuple[str, ...]]] = [
    ("display_updates", ("thinking-display-updates", "'updates'", '"updates"')),
    ("block_binding", ("block_binding", "thinking-binding-controls", "prefix_mismatch_behavior")),
    ("fallbacks", ("fallbacks", "server-side-fallback")),
    ("context_editing", ("context_management", "context-management", "clear_tool_uses")),
    ("compaction", ("compaction", "compact-2026-09-04")),
    ("message_effort", ("mid-conversation-output-config", "output_config: extra inputs", "per-turn effort")),
    ("eager_streaming", ("eager_input_streaming",)),
    ("system_messages", ("role 'system'", 'role "system"', "system message")),
    ("web_tools", ("web_search", "web_fetch")),
    ("display", ("display",)),
    ("auto_cache", ("cache_control",)),
    # Last: generic words that only apply when the specific features above didn't match.
    ("effort", ("effort", "output_config")),
    ("thinking", ("thinking", "adaptive")),
]

# Content another provider put in the transcript (see rein.llm.openai_compat); the
# Messages API rejects it, so it's dropped from the request view, never from history.
_FOREIGN_BLOCK_TYPES = {"reasoning"}
_FOREIGN_KEYS = ("extra_content",)


def _anthropic_view(content: list[Block]) -> list[Block]:
    """``content`` without foreign blocks/keys; the same list object when nothing changes."""
    if not any(b.get("type") in _FOREIGN_BLOCK_TYPES or any(k in b for k in _FOREIGN_KEYS) for b in content):
        return content
    out: list[Block] = []
    for b in content:
        if b.get("type") in _FOREIGN_BLOCK_TYPES:
            continue
        if any(k in b for k in _FOREIGN_KEYS):
            b = {k: v for k, v in b.items() if k not in _FOREIGN_KEYS}
        out.append(b)
    return out


_RETRYABLE_ERROR_TYPES = {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}


def _error_message(e: anthropic.APIStatusError) -> str:
    body = e.body
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    return str(e.message or e)


def _error_type(body: object) -> str | None:
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return err.get("type")
    return None


def _retry_after(e: Exception) -> float | None:
    resp = getattr(e, "response", None)
    if resp is None:
        return None
    try:
        if ms := resp.headers.get("retry-after-ms"):
            return float(ms) / 1000
        if s := resp.headers.get("retry-after"):
            return float(s)
    except ValueError:
        return None
    return None


def classify_error(e: Exception) -> tuple[bool, str]:
    """(retryable, short reason)."""
    anthropic = _sdk()
    if isinstance(e, anthropic.APIStatusError):
        resp = e.response
        if resp is not None and resp.headers.get("x-should-retry") == "false":
            return False, "not retryable"
        if isinstance(e, anthropic.EnforcedSpendLimitReachedError):
            return False, "spend limit reached"
        if isinstance(e, anthropic.RateLimitError):
            return True, "rate limited"
        if isinstance(e, anthropic.OverloadedError):
            return True, "API overloaded"
        if e.status_code >= 500:
            return True, f"server error {e.status_code}"
        if e.status_code in (408, 409):
            return True, f"HTTP {e.status_code}"
        etype = _error_type(e.body)  # mid-stream SSE error events surface with status 200
        if etype in _RETRYABLE_ERROR_TYPES:
            return True, etype.replace("_", " ")
        return False, f"HTTP {e.status_code}"
    if isinstance(e, anthropic.APIConnectionError):  # includes APITimeoutError
        return True, "connection error"
    return False, type(e).__name__


def _backoff(attempt: int, retry_after: float | None) -> float:
    if retry_after is not None:
        return min(max(retry_after, 0.5), 120.0)
    return min(60.0, 2 ** (attempt - 1)) * (0.75 + random.random() * 0.5)


def _dump(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    return obj.to_dict(exclude_none=True)


_KEY_HELP = (
    "Set ANTHROPIC_API_KEY (or ANTHROPIC_AUTH_TOKEN) in the environment, in the project's .env or in "
    "~/.rein/.env (`rein keys set anthropic`), or sign in with `ant auth login`."
)


def make_client(
    settings: Settings, credentials: Credentials | None = None, profile: ProviderProfile | None = None
) -> AsyncAnthropic:
    """An SDK client with explicit credentials: values from ``.env`` files never touch ``os.environ``."""
    kwargs: dict[str, Any] = {"timeout": settings.api.timeout_s, "max_retries": 0}  # we own retries
    custom = profile is not None and profile.name != "anthropic"
    base = (profile.base_url if profile is not None else None) or (None if custom else settings.api.base_url)
    if base is None and credentials is not None and not custom:
        base = credentials.get("ANTHROPIC_BASE_URL")
    if base:
        kwargs["base_url"] = base
    if credentials is not None and profile is not None:
        found = credentials.first(profile.key_envs) if profile.key_envs else None
        if found is not None:
            kwargs["auth_token" if found[0] == "ANTHROPIC_AUTH_TOKEN" else "api_key"] = found[1]
        elif custom:
            # Never fall back to ANTHROPIC_API_KEY for a different endpoint.
            if profile.needs_key:
                raise AuthError(
                    f"No API key for {profile.label}: set {' or '.join(profile.key_envs)} "
                    "(environment, the project's .env or ~/.rein/.env)."
                )
            kwargs["api_key"] = "unused"
    anthropic = _sdk()
    try:
        client = anthropic.AsyncAnthropic(**kwargs)
    except anthropic.AnthropicError as e:  # e.g. no credentials resolvable
        raise AuthError(f"No Anthropic credentials found. {_KEY_HELP} ({e})") from e
    # The SDK only notices missing credentials when it sends a request (as a bare TypeError);
    # say so up front, in words, instead.
    if not (client.api_key or client.auth_token or getattr(client, "credentials", None)):
        raise AuthError(f"No Anthropic credentials found. {_KEY_HELP}")
    return client


class AnthropicProvider:
    def __init__(
        self,
        settings: Settings,
        client: AsyncAnthropic | None = None,
        *,
        credentials: Credentials | None = None,
        profile: ProviderProfile | None = None,
    ) -> None:
        self.settings = settings
        self._client = client
        self.credentials = credentials
        self.profile = profile
        self.features = Features()
        if not settings.api.betas:
            for name in (
                "fallbacks",
                "display_updates",
                "block_binding",
                "context_editing",
                "compaction",
                "message_effort",
            ):
                self.features.disable(name, "betas disabled in config")
        mode = settings.api.eager_input_streaming
        base = (profile.base_url if profile is not None else None) or settings.api.base_url
        custom_gateway = bool(base) and urlparse(base).hostname not in (None, "api.anthropic.com")
        if mode == "off" or (mode == "auto" and custom_gateway):
            self.features.disable(
                "eager_streaming", "off for custom base_url (gateways may reject the field)"
            )
        self.mismatch_behavior = settings.api.thinking_mismatch

    @property
    def client(self) -> AsyncAnthropic:
        if self._client is None:
            self._client = make_client(self.settings, self.credentials, self.profile)
        return self._client

    def spec(self, model: str) -> ModelSpec:
        return get_model(model)

    # ------------------------------------------------------------------ request

    def build_params(self, req: ModelRequest) -> tuple[dict[str, Any], set[str]]:
        spec = get_model(req.model)
        f = self.features
        betas: list[str] = []
        used: set[str] = set()

        def beta(name: str) -> None:
            if name not in betas:
                betas.append(name)

        messages, msg_used = self._request_messages(req.messages, spec)
        used |= msg_used
        p: dict[str, Any] = {
            "model": req.model,
            "max_tokens": min(req.max_tokens, spec.max_output),
            "messages": messages,
        }
        if req.system:
            p["system"] = self._with_ttl(req.system)

        if f.thinking and spec.thinking in ("always", "default_on", "explicit"):
            used.add("thinking")
            thinking: dict[str, Any] = {"type": "adaptive"}
            display = req.thinking_display
            if f.display and display == "updates":
                if spec.display_updates and f.display_updates:
                    thinking["display"] = "updates"
                    beta(BETA_DISPLAY_UPDATES)
                    used |= {"display_updates", "display"}
                else:  # closest stable form that still returns progress text
                    thinking["display"] = "summarized"
                    used.add("display")
            elif f.display and display == "summarized":
                thinking["display"] = "summarized"
                used.add("display")
            if spec.preserved_thinking and f.block_binding:
                thinking["block_binding"] = {"prefix_mismatch_behavior": self.mismatch_behavior}
                beta(BETA_BLOCK_BINDING)
                used.add("block_binding")
            p["thinking"] = thinking

        output_config: dict[str, Any] = {}
        if f.effort and (eff := normalize_effort(spec, req.effort)):
            output_config["effort"] = eff
            used.add("effort")
        if req.output_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": req.output_schema}
        if output_config:
            p["output_config"] = output_config

        if (
            req.allow_fallbacks
            and spec.fallbacks
            and f.fallbacks
            and self.settings.model.fallbacks == "default"
            and req.output_schema is None
        ):
            p["fallbacks"] = "default"
            beta(BETA_FALLBACKS)
            used.add("fallbacks")

        if req.compaction is not None:
            p["compaction"] = req.compaction
            beta(BETA_COMPACTION)
            used.add("compaction")
        elif req.context_editing and spec.context_editing and f.context_editing:
            # `compaction` and `context_management` can't share a request.
            p["context_management"] = req.context_editing
            beta(BETA_CONTEXT_EDITING)
            used.add("context_editing")

        window = p["messages"]
        if any(b.get("type") == "compaction" for m in window[:1] for b in blocks(m)):
            beta(BETA_COMPACTION)  # required on every request that carries the block
        if any(m.get("role") == "system" and "output_config" in m for m in window):
            beta(BETA_MESSAGE_EFFORT)
            used.add("message_effort")

        tools: list[dict[str, Any]] = []
        for t in req.tools:
            td = dict(t)
            if f.eager_streaming:
                td["eager_input_streaming"] = True
                used.add("eager_streaming")
            tools.append(td)
        if f.web_tools and req.server_tools:
            tools.extend(req.server_tools)
            used.add("web_tools")
        if tools:
            p["tools"] = tools

        if req.cache and f.auto_cache:
            cc: dict[str, Any] = {"type": "ephemeral"}
            if self.settings.api.cache_ttl == "1h":
                cc["ttl"] = "1h"
            p["cache_control"] = cc
            used.add("auto_cache")
        if betas:
            p["betas"] = betas
        return p, used

    def _with_ttl(self, system: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.settings.api.cache_ttl != "1h":
            return system
        return [
            {**b, "cache_control": {"type": "ephemeral", "ttl": "1h"}} if "cache_control" in b else b
            for b in system
        ]

    def _request_messages(self, messages: list[Message], spec: ModelSpec) -> tuple[list[Message], set[str]]:
        """Request-time view of the transcript (and the features it uses). Never mutates history."""
        sys_ok = spec.system_messages and self.features.system_messages
        out: list[Message] = []
        used: set[str] = set()
        for m in messages:
            role = m.get("role")
            if role == "system":
                if "output_config" in m and not (self.features.message_effort and sys_ok):
                    continue  # per-message effort marker the model/API can't take
                if not sys_ok:
                    c = m.get("content")
                    txt = c if isinstance(c, str) else "".join(b.get("text", "") for b in c or [])
                    if txt:
                        out.append(
                            {
                                "role": "user",
                                "content": [text_block(f"<system-reminder>\n{txt}\n</system-reminder>")],
                            }
                        )
                    continue
                # Sent as a real system message: if the API rejects that, negotiation must be
                # able to switch it off, or every later request in this session would fail.
                used.add("system_messages")
            elif role == "assistant" and isinstance(m.get("content"), list):
                content = m["content"]
                if self.features.strip_thinking:
                    content = [b for b in content if b.get("type") not in ("thinking", "redacted_thinking")]
                content = _anthropic_view(content)
                if content is not m["content"]:
                    if not content:
                        continue
                    m = {**m, "content": content}
            out.append(m)
        return out, used

    # ------------------------------------------------------------------ stream

    def _feature_from_error(
        self, msg: str, used: set[str], params: dict[str, Any] | None = None
    ) -> str | None:
        low = msg.lower()
        structured = bool(params and "format" in (params.get("output_config") or {}))
        for name, sigs in _FEATURE_SIGNATURES:
            if name == "effort" and structured:
                # A rejected output_config.format (a schema the API won't take) also says
                # "output_config"; only a message naming effort itself disables effort.
                sigs = ("effort",)
            if name in used and any(s in low for s in sigs):
                return name
        return None

    async def stream(self, req: ModelRequest) -> AsyncIterator[StreamEvent]:
        anthropic = _sdk()
        attempt = 0
        renegotiations = 0
        while True:
            params, used = self.build_params(req)
            emitted = False
            t0 = time.monotonic()
            try:
                async with self.client.beta.messages.stream(**params) as s:
                    async for ev in s:
                        out = _translate(ev)
                        if out is not None:
                            emitted = emitted or out.kind in (
                                "text",
                                "thinking",
                                "tool_start",
                                "thinking_start",
                            )
                            yield out
                    final = await s.get_final_message()
                    request_id = getattr(s, "request_id", None)
                yield StreamEvent(
                    "done", response=self._response(final, req, time.monotonic() - t0, request_id)
                )
                return
            except anthropic.BadRequestError as e:
                msg = _error_message(e)
                if "bound to a different conversation" in msg and renegotiations < 8:
                    renegotiations += 1
                    # The history was edited somewhere (a harness bug or an external edit).
                    # Degrade instead of failing: let the API drop invalid thinking, or strip it.
                    if self.features.block_binding and self.mismatch_behavior == "error":
                        self.mismatch_behavior = "drop_block"
                    else:
                        self.features.strip_thinking = True
                    log.error("thinking prefix check failed; degrading: %s", msg)
                    if emitted:
                        yield StreamEvent("reset", text="conversation prefix changed")
                    yield StreamEvent("retry", text="conversation prefix changed; dropping stale thinking")
                    continue
                name = self._feature_from_error(msg, used, params)
                if name and renegotiations < 8 and self.features.disable(name, msg[:300]):
                    renegotiations += 1
                    log.warning("API rejected feature %s; disabling for this session: %s", name, msg)
                    if emitted:
                        yield StreamEvent("reset", text=f"retrying without {name}")
                    yield StreamEvent("retry", text=f"API rejected '{name}'; continuing without it")
                    continue
                low = msg.lower()
                if "prompt is too long" in low or "too many tokens" in low or "context window" in low:
                    raise ContextOverflowError(msg, status=400) from e
                raise ProviderError(f"Request rejected by the API: {msg}", status=400) from e
            except anthropic.AuthenticationError as e:
                raise AuthError(f"Authentication failed: {_error_message(e)}. {_KEY_HELP}", status=401) from e
            except anthropic.PermissionDeniedError as e:
                raise ProviderError(f"Permission denied by the API: {_error_message(e)}", status=403) from e
            except anthropic.NotFoundError as e:
                raise ProviderError(
                    f"Not found: {_error_message(e)} (model {req.model!r}?)", status=404
                ) from e
            except (anthropic.RequestTooLargeError, anthropic.ContentTooLargeError) as e:
                raise ContextOverflowError(f"Request too large: {_error_message(e)}", status=413) from e
            except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
                retryable, reason = classify_error(e)
                if not retryable or attempt >= self.settings.api.max_retries:
                    detail = _error_message(e) if isinstance(e, anthropic.APIStatusError) else str(e)
                    raise ProviderError(
                        f"{reason}: {detail}", retryable=retryable, status=getattr(e, "status_code", None)
                    ) from e
                attempt += 1
                delay = _backoff(attempt, _retry_after(e))
                log.warning("retrying (%s) in %.1fs, attempt %d", reason, delay, attempt)
                if emitted:
                    yield StreamEvent("reset", text=reason)
                yield StreamEvent("retry", text=f"{reason}; retrying", delay=delay)
                await asyncio.sleep(delay)
            except TypeError as e:
                if "authentication method" in str(e):  # credentials vanished (e.g. a profile expired)
                    raise AuthError(f"No Anthropic credentials found. {_KEY_HELP}") from e
                raise
            except ValueError as e:
                # Under eager input streaming the SDK raises ValueError for tool-input
                # JSON it cannot parse at all. No tool_use id to answer: re-issue.
                if "tool parameter JSON" not in str(e) or attempt >= 2:
                    raise
                attempt += 1
                if emitted:
                    yield StreamEvent("reset", text="malformed tool input")
                yield StreamEvent("retry", text="model emitted malformed tool input; re-issuing")

    def _response(
        self, final: Any, req: ModelRequest, latency: float, request_id: str | None
    ) -> ModelResponse:
        spec = get_model(req.model)
        content = serialize_sdk_blocks(final.content)
        u = final.usage
        ctx = _usage_from(u, self.settings.api.cache_ttl)
        ctx.cost_usd = get_model(final.model or req.model).cost(
            input_tokens=ctx.input_tokens,
            output_tokens=ctx.output_tokens,
            cache_read=ctx.cache_read,
            cache_write_5m=ctx.cache_write_5m,
            cache_write_1h=ctx.cache_write_1h,
        )
        total = TokenUsage()
        served_by_fallback = False
        if u.iterations:
            for it in u.iterations:
                iu = _usage_from(it, self.settings.api.cache_ttl)
                m = get_model(getattr(it, "model", None) or req.model)
                iu.cost_usd = m.cost(
                    input_tokens=iu.input_tokens,
                    output_tokens=iu.output_tokens,
                    cache_read=iu.cache_read,
                    cache_write_5m=iu.cache_write_5m,
                    cache_write_1h=iu.cache_write_1h,
                )
                total = total + iu
                served_by_fallback = served_by_fallback or it.type == "fallback_message"
        else:
            total = ctx
        transformations = [_dump(t) for t in (final.input_transformations or [])]
        for t in transformations:
            if t.get("reason") == "prefix_binding_mismatch":
                log.warning("API dropped thinking after a history edit: %s", t)
        edits = []
        if final.context_management is not None:
            edits = [_dump(x) for x in final.context_management.applied_edits or []]
        return ModelResponse(
            content=content,
            stop_reason=final.stop_reason,
            model=final.model or spec.id,
            usage=total,
            context=ctx,
            stop_details=_dump(final.stop_details) if final.stop_details else None,
            request_id=request_id,
            fallback_served=served_by_fallback,
            input_transformations=transformations,
            applied_edits=edits,
            latency_s=latency,
        )

    async def count_tokens(self, req: ModelRequest) -> int | None:
        params, _ = self.build_params(req)
        allowed = {
            "messages",
            "model",
            "system",
            "thinking",
            "tools",
            "output_config",
            "context_management",
            "betas",
        }
        anthropic = _sdk()
        try:
            r = await self.client.beta.messages.count_tokens(
                **{k: v for k, v in params.items() if k in allowed}
            )
            return int(r.input_tokens)
        except anthropic.AnthropicError as e:
            log.info("count_tokens failed: %s", e)
            return None

    async def model_info(self, model: str) -> dict[str, Any] | None:
        anthropic = _sdk()
        try:
            info = await self.client.beta.models.retrieve(model)
            return info.to_dict(exclude_none=True)
        except anthropic.AnthropicError as e:
            log.info("models.retrieve failed: %s", e)
            return None

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()


def _usage_from(u: Any, ttl: str) -> TokenUsage:
    write = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
    cc = getattr(u, "cache_creation", None)
    if cc is not None:
        w5, w1 = int(cc.ephemeral_5m_input_tokens or 0), int(cc.ephemeral_1h_input_tokens or 0)
    else:
        w5, w1 = (0, write) if ttl == "1h" else (write, 0)
    return TokenUsage(
        input_tokens=int(u.input_tokens or 0),
        output_tokens=int(u.output_tokens or 0),
        cache_read=int(getattr(u, "cache_read_input_tokens", 0) or 0),
        cache_write_5m=w5,
        cache_write_1h=w1,
    )


def _translate(ev: Any) -> StreamEvent | None:
    t = ev.type
    if t == "text":
        return StreamEvent("text", text=ev.text)
    if t == "thinking":
        return StreamEvent("thinking", text=ev.thinking)
    if t == "citation":
        return StreamEvent("citation", block=_dump(ev.citation))
    if t == "content_block_start":
        cb = ev.content_block
        if cb.type in ("thinking", "redacted_thinking"):
            return StreamEvent("thinking_start", index=ev.index)
        if cb.type == "tool_use":
            return StreamEvent("tool_start", index=ev.index, block={"id": cb.id, "name": cb.name})
        if cb.type == "fallback":
            return StreamEvent("fallback", index=ev.index, block=_dump(cb))
        return None
    if t == "content_block_stop":
        return StreamEvent("block_stop", index=ev.index, block=_dump(ev.content_block))
    return None


def server_tool_definitions(settings: Settings, spec: ModelSpec) -> list[dict[str, Any]]:
    """Anthropic-hosted web tools (executed server-side, results cited)."""
    version = spec.web_tools
    if not version:
        return []
    tools: list[dict[str, Any]] = []
    domains: dict[str, Any] = {}
    if settings.web.allowed_domains:  # the API accepts one list or the other, never both
        domains["allowed_domains"] = settings.web.allowed_domains
    elif settings.web.blocked_domains:
        domains["blocked_domains"] = settings.web.blocked_domains
    if settings.web.search:
        tools.append(
            {
                "type": f"web_search_{version}",
                "name": "web_search",
                "max_uses": settings.web.max_uses,
                **domains,
            }
        )
    if settings.web.fetch:
        fetch_version = version if version == "20260209" else "20250910"
        tools.append(
            {
                "type": f"web_fetch_{fetch_version}",
                "name": "web_fetch",
                "max_uses": settings.web.max_uses,
                "citations": {"enabled": True},
                "max_content_tokens": 20_000,
                **domains,
            }
        )
    return tools
