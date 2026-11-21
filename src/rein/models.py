"""Model catalog: provider, context windows, pricing and per-model API capabilities.

The newest Claude models differ in which request shapes they accept (thinking
config, mid-conversation system messages, fallbacks, progress-update display).
Encoding that here keeps request building declarative; unknown models get the
provider's conservative defaults, and features they turn out not to support are
negotiated off at runtime (see the providers' feature negotiation).

Prices are USD per million tokens, taken from each provider's documentation on
2026-11-21. They change often: override any entry, or add new models, in the
configuration under ``[models."<id>"]`` (see ``rein.example.toml``). A model
whose price is unknown reports $0 and is flagged instead of guessed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, replace
from typing import Any, Literal

from rein.providers import BUILTIN, infer_provider, split_provider

Thinking = Literal["always", "default_on", "explicit", "budget", "none"]
EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True, slots=True)
class ModelSpec:
    id: str
    provider: str = "anthropic"
    context_window: int = 200_000
    max_output: int = 64_000
    price_in: float = 3.0  # USD per million input tokens
    price_out: float = 15.0
    cache_read_mult: float = 0.1  # cache reads relative to base input price
    # Some models price long prompts higher (e.g. Haiku 5.5 above 100K tokens).
    long_context_threshold: int | None = None
    long_context_mult: float = 1.0
    # "always": thinking can't be disabled; omit the param or send adaptive.
    # "default_on": adaptive when omitted. "explicit": must send adaptive to think.
    thinking: Thinking = "explicit"
    effort_levels: tuple[str, ...] = ("low", "medium", "high", "max")
    system_messages: bool = False  # role:"system" entries inside messages[]
    fallbacks: bool = False  # server-side refusal fallbacks ("default" form)
    display_updates: bool = False  # thinking.display="updates"
    preserved_thinking: bool = False  # history-editing check on thinking blocks
    compaction: bool = False  # on-demand server compaction (compact-2026-09-04)
    context_editing: bool = True
    web_tools: str | None = "20260209"
    vision: bool = True  # image inputs
    reasoning: bool = True  # OpenAI-compatible: send a reasoning_effort value
    priced: bool = True  # False: price unknown, cost is reported as 0
    known: bool = True

    def cost(
        self,
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read: int = 0,
        cache_write_5m: int = 0,
        cache_write_1h: int = 0,
    ) -> float:
        if not self.priced:
            return 0.0
        total_prompt = input_tokens + cache_read + cache_write_5m + cache_write_1h
        mult = (
            self.long_context_mult
            if self.long_context_threshold and total_prompt > self.long_context_threshold
            else 1.0
        )
        pin, pout = self.price_in * mult, self.price_out * mult
        usd = (
            input_tokens * pin
            + cache_read * pin * self.cache_read_mult
            + cache_write_5m * pin * 1.25
            + cache_write_1h * pin * 2.0
            + output_tokens * pout
        )
        return usd / 1_000_000


def _claude5(model_id: str, **kw: Any) -> ModelSpec:
    """Claude 5-generation defaults: 1M window, 128K output, five effort levels."""
    base = ModelSpec(
        model_id,
        context_window=1_000_000,
        max_output=128_000,
        effort_levels=EFFORT_ORDER,
        system_messages=True,
        compaction=True,
    )
    return replace(base, **kw)


def _compat(model_id: str, provider: str, **kw: Any) -> ModelSpec:
    """A Chat Completions model: none of the Anthropic-only request features apply."""
    base = ModelSpec(
        model_id,
        provider=provider,
        thinking="none",
        effort_levels=(),
        context_editing=False,
        web_tools=None,
    )
    return replace(base, **kw)


CATALOG: dict[str, ModelSpec] = {
    m.id: m
    for m in [
        # --- Anthropic ---------------------------------------------------------------
        _claude5(
            "claude-fable-5-2",
            price_in=8,
            price_out=40,
            cache_read_mult=0.025,
            thinking="always",
            fallbacks=True,
            display_updates=True,
            preserved_thinking=True,
        ),
        _claude5(
            "claude-opus-5-5",
            price_in=4,
            price_out=20,
            cache_read_mult=0.05,
            thinking="always",
            fallbacks=True,
            display_updates=True,
            preserved_thinking=True,
        ),
        _claude5(
            "claude-sonnet-5-5",
            price_in=2,
            price_out=10,
            cache_read_mult=0.05,
            thinking="default_on",
            fallbacks=True,
            display_updates=True,
            preserved_thinking=True,
        ),
        _claude5(
            "claude-haiku-5-5",
            price_in=0.10,
            price_out=0.50,
            thinking="default_on",
            long_context_threshold=100_000,
            long_context_mult=5.0,
            preserved_thinking=True,
        ),
        _claude5("claude-opus-5", price_in=5, price_out=25, thinking="default_on", fallbacks=True),
        _claude5("claude-sonnet-5", price_in=2, price_out=10, thinking="default_on", system_messages=False),
        _claude5("claude-opus-4-8", price_in=5, price_out=25, thinking="explicit"),
        _claude5(
            "claude-sonnet-4-6",
            price_in=3,
            price_out=15,
            thinking="explicit",
            system_messages=False,
            effort_levels=("low", "medium", "high", "max"),
        ),
        ModelSpec(
            "claude-haiku-4-5",
            context_window=200_000,
            max_output=64_000,
            price_in=1,
            price_out=5,
            thinking="budget",
            effort_levels=(),
            web_tools="20250305",
        ),
        # --- OpenAI (developers.openai.com model pages; cached-input ratio assumed 0.1) --
        _compat("gpt-5.4", "openai", context_window=400_000, max_output=128_000, price_in=2.5, price_out=15),
        _compat(
            "gpt-5.4-mini", "openai", context_window=400_000, max_output=128_000, price_in=0.75, price_out=4.5
        ),
        _compat(
            "gpt-5.4-nano", "openai", context_window=400_000, max_output=128_000, price_in=0.2, price_out=1.25
        ),
        # --- Google Gemini (ai.google.dev pricing page; Flash prices are the 2026 rate,
        #     implicit-cache discount assumed 75%) ---------------------------------------
        _compat(
            "gemini-3.8-flash",
            "gemini",
            context_window=1_048_576,
            max_output=65_536,
            price_in=1.35,
            price_out=6.75,
            cache_read_mult=0.25,
        ),
        _compat(
            "gemini-3.5-flash-lite",
            "gemini",
            context_window=1_048_576,
            max_output=65_536,
            price_in=0.30,
            price_out=2.50,
            cache_read_mult=0.25,
        ),
        _compat(
            "gemini-2.5-flash-lite",
            "gemini",
            context_window=1_048_576,
            max_output=65_536,
            price_in=0.10,
            price_out=0.40,
            cache_read_mult=0.25,
        ),
        # --- DeepSeek (api-docs.deepseek.com pricing; peak-hour rates, off-peak is half;
        #     cache-hit ratio assumed 0.1; images not sent until verified) ----------------
        _compat(
            "deepseek-flash",
            "deepseek",
            context_window=1_048_576,
            max_output=393_216,
            price_in=0.30,
            price_out=1.20,
            vision=False,
        ),
        _compat(
            "deepseek-v4-pro",
            "deepseek",
            context_window=1_048_576,
            max_output=393_216,
            price_in=1.32,
            price_out=3.96,
            vision=False,
        ),
    ]
}
# Legacy name the API still accepts (served by the current Flash model).
CATALOG["deepseek-v4-flash"] = replace(CATALOG["deepseek-flash"], id="deepseek-v4-flash")

# ---------------------------------------------------------------------------- overrides

_OVERRIDES: dict[str, dict[str, Any]] = {}
_PROVIDER_NAMES: set[str] = set(BUILTIN)
_PROVIDER_DEFAULTS: dict[str, dict[str, Any]] = {}
_SPEC_FIELDS = {f.name for f in fields(ModelSpec)}


def configure(
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
    providers: Mapping[str, Mapping[str, Any]] | Iterable[str] = (),
) -> None:
    """Install ``[models.*]`` overrides and the configured provider names (process-wide).

    ``providers`` maps a provider name to defaults for its unknown models
    (``vision``, ``context_window``, ``max_output``), or is a plain list of names.
    """
    _OVERRIDES.clear()
    for model_id, ov in (overrides or {}).items():
        clean = {k: v for k, v in ov.items() if v is not None and k in _SPEC_FIELDS}
        if "effort_levels" in clean:
            clean["effort_levels"] = tuple(clean["effort_levels"])
        _OVERRIDES[model_id] = clean
    _PROVIDER_NAMES.clear()
    _PROVIDER_NAMES.update(BUILTIN)
    _PROVIDER_DEFAULTS.clear()
    if isinstance(providers, Mapping):
        for name, d in providers.items():
            _PROVIDER_NAMES.add(name)
            _PROVIDER_DEFAULTS[name] = dict(d)
    else:
        _PROVIDER_NAMES.update(providers)


def provider_names() -> set[str]:
    return set(_PROVIDER_NAMES)


def _provider_default(model_id: str, provider: str) -> ModelSpec:
    if provider == "anthropic":
        # Unknown Claude model: try the current request shape; thinking/effort/beta features it
        # rejects are switched off by the provider's feature negotiation instead of failing.
        return ModelSpec(model_id, known=False, context_editing=False, web_tools="20250305", priced=False)
    profile = BUILTIN.get(provider)
    extra = _PROVIDER_DEFAULTS.get(provider, {})
    return _compat(
        model_id,
        provider,
        context_window=int(extra.get("context_window") or (profile.default_context if profile else 32_768)),
        max_output=int(extra.get("max_output") or (profile.default_max_output if profile else 8_192)),
        vision=bool(extra.get("vision", profile.vision if profile else False)),
        priced=False,
        known=False,
    )


def _base_spec(model_id: str) -> ModelSpec:
    prefix, bare = split_provider(model_id, _PROVIDER_NAMES)
    if prefix is not None:
        inner = _base_spec(bare)
        if inner.provider != prefix:
            inner = replace(inner, provider=prefix)
        if not inner.known:  # e.g. "ollama/qwen3": the prefix's defaults, not the name's
            inner = replace(_provider_default(bare, prefix), id=bare)
        return replace(inner, id=model_id)
    if model_id in CATALOG:
        return CATALOG[model_id]
    # Dated snapshots ("claude-opus-5-5-20261101", "gpt-5.4-mini-2026-03-17"): longest prefix wins.
    best = max((k for k in CATALOG if model_id.startswith(k)), key=len, default=None)
    if best is not None:
        return replace(CATALOG[best], id=model_id)
    return _provider_default(model_id, infer_provider(model_id) or "anthropic")


def get_model(model_id: str) -> ModelSpec:
    """Catalog entry for ``model_id`` with configuration overrides applied."""
    spec = _base_spec(model_id)
    _, bare = split_provider(model_id, _PROVIDER_NAMES)
    ov = _OVERRIDES.get(model_id) or _OVERRIDES.get(bare)
    if ov:
        changes = dict(ov)
        if "provider" in changes and changes["provider"] != spec.provider and not spec.known:
            base = _provider_default(spec.id, str(changes["provider"]))
            spec = replace(base, id=spec.id)
        if {"price_in", "price_out"} & changes.keys():
            changes["priced"] = True
        changes.setdefault("known", True)
        spec = replace(spec, **changes)
    return spec


def normalize_effort(spec: ModelSpec, effort: str | None) -> str | None:
    """Map an effort level onto the closest level the model supports."""
    if not effort or not spec.effort_levels:
        return None
    if effort in spec.effort_levels:
        return effort
    if effort not in EFFORT_ORDER:
        return None
    idx = EFFORT_ORDER.index(effort)
    for cand in EFFORT_ORDER[idx::-1]:  # step down to the nearest supported level
        if cand in spec.effort_levels:
            return cand
    return spec.effort_levels[0]
