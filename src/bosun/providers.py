"""Model providers: built-in profiles, user-configured endpoints, and model routing.

A model id selects its provider in one of two ways:

* an explicit ``provider/`` prefix: ``deepseek/deepseek-flash``,
  ``openrouter/qwen/qwen3-coder``, ``local/llama3`` (any ``[providers.<name>]``);
* otherwise by name: ``claude-*`` -> Anthropic, ``gpt-*`` / ``o3`` / ``o4-*`` -> OpenAI,
  ``gemini-*`` / ``gemma-*`` -> Gemini, ``deepseek-*`` -> DeepSeek. Anything
  else goes to Anthropic, as before this module existed.

Two wire protocols are spoken: the Anthropic Messages API (``kind="anthropic"``)
and OpenAI-style Chat Completions (``kind="openai"``), which OpenAI, Gemini,
DeepSeek, OpenRouter, Ollama, vLLM and LM Studio all accept. Per-provider quirks
live in the profile so the provider code stays declarative.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from bosun.config import Settings

Kind = Literal["anthropic", "openai"]


@dataclass(frozen=True, slots=True)
class ProviderProfile:
    name: str
    label: str
    kind: Kind
    base_url: str | None
    key_envs: tuple[str, ...]  # variables holding the API key, first match wins; () = no key needed
    default_model: str | None = None
    small_model: str | None = None  # background work: memory extraction, contextual retrieval
    # --- Chat Completions quirks (kind="openai") ---
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    # bosun effort level -> the provider's reasoning_effort value (None: send nothing).
    effort_map: Mapping[str, str | None] | None = None
    json_schema: bool = True  # response_format json_schema (else json_object + schema in the prompt)
    echo_reasoning: bool = False  # send reasoning_content back on assistant turns (DeepSeek, with tools)
    thought_signatures: bool = False  # keep tool_calls[].extra_content and send it back (Gemini)
    stream_usage: bool = True  # stream_options.include_usage
    # Defaults for models of this provider that aren't in the catalog.
    vision: bool = True
    default_context: int = 128_000
    default_max_output: int = 32_000
    headers: Mapping[str, str] = field(default_factory=dict)
    extra_body: Mapping[str, object] = field(default_factory=dict)
    timeout_s: float | None = None
    max_retries: int | None = None
    custom: bool = False

    @property
    def needs_key(self) -> bool:
        return bool(self.key_envs)


_OPENAI_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}
_GEMINI_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
# DeepSeek documents none | low | high | max; "medium" maps to the model default (thinking on).
_DEEPSEEK_EFFORT: dict[str, str | None] = {
    "low": "low",
    "medium": None,
    "high": "high",
    "xhigh": "max",
    "max": "max",
}

BUILTIN: dict[str, ProviderProfile] = {
    p.name: p
    for p in (
        ProviderProfile(
            "anthropic",
            "Anthropic",
            "anthropic",
            None,
            ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
            default_model="claude-opus-5-5",
            small_model="claude-haiku-5-5",
            default_context=200_000,
            default_max_output=64_000,
        ),
        ProviderProfile(
            "openai",
            "OpenAI",
            "openai",
            "https://api.openai.com/v1",
            ("OPENAI_API_KEY",),
            default_model="gpt-5.4-mini",
            small_model="gpt-5.4-nano",
            max_tokens_param="max_completion_tokens",
            effort_map=_OPENAI_EFFORT,
        ),
        ProviderProfile(
            "gemini",
            "Google Gemini",
            "openai",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
            default_model="gemini-3.8-flash",
            small_model="gemini-3.5-flash-lite",
            effort_map=_GEMINI_EFFORT,
            thought_signatures=True,
            default_context=1_048_576,
            default_max_output=65_536,
        ),
        ProviderProfile(
            "deepseek",
            "DeepSeek",
            "openai",
            "https://api.deepseek.com",
            ("DEEPSEEK_API_KEY",),
            default_model="deepseek-flash",
            small_model="deepseek-flash",
            effort_map=_DEEPSEEK_EFFORT,
            json_schema=False,
            echo_reasoning=True,
            vision=False,
            default_context=1_048_576,
            default_max_output=65_536,
        ),
        ProviderProfile(
            "openrouter",
            "OpenRouter",
            "openai",
            "https://openrouter.ai/api/v1",
            ("OPENROUTER_API_KEY",),
        ),
        ProviderProfile(
            "ollama",
            "Ollama (local)",
            "openai",
            "http://localhost:11434/v1",
            (),
            json_schema=False,
            vision=False,
            default_context=32_768,
            default_max_output=8_192,
        ),
    )
}

_OPENAI_NAME = re.compile(r"^(gpt-|chatgpt-|codex-|o\d)")


def infer_provider(model_id: str) -> str | None:
    """Provider implied by a bare model name, or None when the name says nothing."""
    m = model_id.lower()
    if m.startswith("claude"):
        return "anthropic"
    if _OPENAI_NAME.match(m):
        return "openai"
    if m.startswith(("gemini-", "gemma-")):
        return "gemini"
    if m.startswith("deepseek"):
        return "deepseek"
    return None


def split_provider(model_id: str, known: set[str] | frozenset[str] | None = None) -> tuple[str | None, str]:
    """``"deepseek/deepseek-flash"`` -> (``"deepseek"``, ``"deepseek-flash"``); unknown prefixes stay."""
    head, sep, tail = model_id.partition("/")
    names = known if known is not None else set(BUILTIN)
    if sep and tail and head in names:
        return head, tail
    return None, model_id


def profiles(settings: Settings | None = None) -> dict[str, ProviderProfile]:
    """Built-in profiles merged with ``[providers.<name>]`` from the configuration."""
    out = dict(BUILTIN)
    if settings is None:
        return out
    for name, pc in settings.providers.items():
        base = out.get(name)
        if base is None:
            base = ProviderProfile(
                name, name, pc.kind or "openai", pc.base_url, (), custom=True, json_schema=False
            )
        changes: dict[str, object] = {}
        if pc.kind and pc.kind != base.kind:
            changes["kind"] = pc.kind
        if pc.base_url:
            changes["base_url"] = pc.base_url.rstrip("/")
        if pc.api_key_env is not None:
            changes["key_envs"] = (pc.api_key_env,) if pc.api_key_env else ()
        for attr in ("json_schema", "echo_reasoning", "max_tokens_param", "timeout_s", "max_retries"):
            if (v := getattr(pc, attr)) is not None:
                changes[attr] = v
        if pc.headers:
            changes["headers"] = {**base.headers, **pc.headers}
        if pc.extra_body:
            changes["extra_body"] = {**base.extra_body, **pc.extra_body}
        if pc.default_model:
            changes["default_model"] = pc.default_model
        if pc.small_model:
            changes["small_model"] = pc.small_model
        out[name] = replace(base, **changes)  # type: ignore[arg-type]
    return out


@dataclass(frozen=True, slots=True)
class Route:
    provider: ProviderProfile
    model: str  # the id to send to the API (prefix removed)


def route(model_id: str, settings: Settings | None = None) -> Route:
    """Which provider serves ``model_id``, and the model id that provider expects."""
    from bosun.models import get_model

    table = profiles(settings)
    prefix, bare = split_provider(model_id, set(table))
    name = prefix or get_model(model_id).provider
    profile = table.get(name) or table["anthropic"]
    return Route(profile, bare)


def all_key_envs(settings: Settings | None = None) -> set[str]:
    """Every variable that holds a provider API key (scrubbed from tool subprocesses)."""
    names = {n for p in profiles(settings).values() for n in p.key_envs}
    names |= {"VOYAGE_API_KEY", "BOSUN_EMBEDDINGS_API_KEY", "BOSUN_RERANK_API_KEY"}
    return names
