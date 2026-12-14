"""Layered configuration.

Precedence (later wins): built-in defaults < ``~/.bosun/config.toml`` <
``<project>/.bosun/config.toml`` (committed) < ``<project>/.bosun/config.local.toml``
(personal) < environment variables < CLI flags.

Dicts merge recursively. Permission rule lists and hooks *accumulate* across
layers (a project can add rules without erasing the user's); every other list
is replaced by the later layer.

"Environment variables" means the process environment first, then ``.env``
files (see :mod:`bosun.credentials`), so ``BOSUN_MODEL=deepseek-flash`` can live
next to the API key in ``.env``.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from bosun import trust
from bosun.paths import atomic_write, bosun_home, project_state_dir

Effort = Literal["low", "medium", "high", "xhigh", "max"]
PermissionMode = Literal["default", "accept-edits", "plan", "bypass"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelConfig(_Model):
    # Any model id: "claude-opus-5-5", "gpt-5.4-mini", "gemini-3.8-flash", "deepseek-flash", or
    # "<provider>/<model>" for OpenRouter, Ollama and [providers.<name>] endpoints.
    name: str = "claude-opus-5-5"
    # Opus 5.5 defaults to "medium" server-side; we always send effort explicitly
    # so behaviour doesn't drift when the API default changes.
    effort: Effort = "medium"
    max_tokens: int = 64_000  # thinking counts toward this; 64K suits long agentic turns
    # "updates": progress notes between tool calls come back as readable text
    # while raw reasoning stays hidden. "summarized" also returns reasoning summaries.
    thinking_display: Literal["updates", "summarized", "omitted"] = "updates"
    # Cheap model for bulk background work (memory extraction, contextual retrieval).
    # None: the main model's provider picks (claude-haiku-5-5, gpt-5.4-nano, gemini-3.5-flash-lite,
    # deepseek-flash), so background work never goes to a provider you didn't choose.
    small_model: str | None = None
    # Server-side refusal fallbacks ("default" = API picks the model per category).
    fallbacks: Literal["default", "off"] = "default"


class PackConsent(_Model):
    """``[packs.<name>]``, read from your own ~/.bosun/config.toml only (bosun.residency)."""

    # A pack with models = "local" may use a remote model, embedding service and reranker: free text
    # (notes, letters) then reaches that provider unredacted.
    allow_remote: bool = False
    # Hosts on your network you trust with this pack's data (an inference server you run): names or addresses
    # as they appear in the URLs. Without them, only this machine (loopback) counts as local.
    local_hosts: list[str] = Field(default_factory=list)


class ApiConfig(_Model):
    base_url: str | None = None  # Anthropic API base URL (gateways); see also [providers.*]
    timeout_s: float = 600.0
    max_retries: int = 4
    # Master switch for beta features. Individual betas also auto-disable for the
    # session if the API rejects them (see bosun.llm.anthropic_provider.Features).
    betas: bool = True
    thinking_mismatch: Literal["drop_block", "error"] = "drop_block"
    eager_input_streaming: Literal["auto", "on", "off"] = "auto"
    cache_ttl: Literal["5m", "1h"] = "5m"


class ContextConfig(_Model):
    # Effective context budget. Models have 1M windows, but cost and quality both
    # favour a smaller working set; raise this deliberately.
    budget_tokens: int = 200_000
    compact_at: float = Field(default=0.8, gt=0.1, le=0.98)
    compaction: Literal["auto", "server", "client", "off"] = "auto"
    compaction_instructions: str | None = None
    clear_tool_results: bool = True  # server-side context editing (never breaks thinking)
    clear_trigger_tokens: int = 120_000
    keep_tool_uses: int = 6
    clear_at_least_tokens: int = 20_000
    tool_result_max_chars: int = 40_000
    max_turns: int = 100  # model calls per user message


class PermissionsConfig(_Model):
    mode: PermissionMode = "default"
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    additional_dirs: list[str] = Field(default_factory=list)
    protect_secrets: bool = True  # ask before reading .env, keys, credentials


class ShellConfig(_Model):
    timeout_s: float = 120.0
    max_timeout_s: float = 600.0
    # default: bash ($SHELL when it is bash, else bash on PATH); on Windows, Git Bash. Another shell can
    # be named, but the read-only classifier models bash: with any other shell every command asks.
    shell: str | None = None
    # Remove provider API keys (ANTHROPIC_API_KEY, OPENAI_API_KEY, ...) from the environment
    # of commands the agent runs, so `printenv` or a prompt-injected script can't read them.
    scrub_env: bool = True
    # More variables to remove from every command and hook (fnmatch patterns on the name, e.g.
    # "AWS_*", "GH_TOKEN"). Commands auto-approved as read-only never see credential-like variables.
    scrub_env_extra: list[str] = Field(default_factory=list)


DEFAULT_REDACT = ("secrets",)


class SpendConfig(_Model):
    """``[spend]``: ceilings on what model calls may cost, in US dollars (bosun.spend). Checked before every
    model call; reaching one stops the turn. Unset: no ceiling. A project's own config may lower a ceiling
    but never raise it (the lowest value across your config and the project's applies)."""

    session_usd: float | None = Field(default=None, gt=0)  # one conversation, its sub-agents included
    daily_usd: float | None = Field(default=None, gt=0)  # every session on this machine since local midnight
    monthly_usd: float | None = Field(default=None, gt=0)  # every session on this machine this calendar month


class SandboxConfig(_Model):
    """``[sandbox]``: an OS sandbox around the commands the agent runs (bosun.sandbox). Your machine's
    policy, so only ~/.bosun/config.toml (or ``--sandbox``) may set it, never a repository."""

    # off: commands run with your privileges, as before. on: in the sandbox where the platform has one
    # (Linux: bubblewrap; macOS: sandbox-exec), else as before with a warning. required: never outside it.
    mode: Literal["off", "on", "required"] = "off"
    # Sandboxed commands reach the network. Off, they can't send what they read anywhere.
    network: bool = False
    # With the network off: hosts commands may still reach over HTTP(S), through a filtering proxy
    # (bosun.netproxy): "pypi.org", "*.npmjs.org" (subdomains), "example.com:8443". Tools must honour
    # HTTPS_PROXY; a host listed here can receive what a command sends it.
    allowed_hosts: list[str] = Field(default_factory=list)
    # Commands that would ask run without asking, because the sandbox contains them. Only with the network
    # off (allowed_hosts may be set), and never for opaque commands or ones that get a danger warning; deny rules and plan mode still
    # apply. Inside the project such a command can change anything: keep your work in git.
    auto_allow: bool = False
    # More paths commands may write besides the project, permissions.additional_dirs and a private /tmp
    # (e.g. "~/.cache", "~/.npm"); ~ expands, relative paths are from the project.
    writable: list[str] = Field(default_factory=list)
    # More paths commands may not read, on top of bosun's home and the usual credential stores.
    hidden: list[str] = Field(default_factory=list)

    @field_validator("allowed_hosts")
    @classmethod
    def _hosts(cls, v: list[str]) -> list[str]:
        from bosun.netproxy import parse_pattern

        for raw in v:
            parse_pattern(raw)  # (raises ValueError with what is wrong)
        return v


class WebConfig(_Model):
    search: bool = True  # Anthropic server-side web search
    fetch: bool = True  # Anthropic server-side web fetch (only URLs already in context)
    max_uses: int = 8
    allowed_domains: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(default_factory=list)


class RagConfig(_Model):
    paths: list[str] = Field(default_factory=list)  # project-relative dirs/files to index
    # Paths that resolve outside the project (absolute paths, `..`, a symlinked directory) are skipped
    # unless this is set: indexed passages go to the model and, with remote embeddings, to that provider.
    allow_outside_project: bool = False
    auto_index: bool = True  # incrementally refresh at startup (in the background)
    embeddings: Literal["auto", "voyage", "fastembed", "openai-compatible", "hash", "none"] = "auto"
    embedding_model: str | None = None
    embedding_base_url: str | None = None  # for openai-compatible servers (Ollama, vLLM, ...)
    chunk_tokens: int = 450
    chunk_overlap_tokens: int = 60
    top_k: int = 6
    # A reranker re-scores the best fused candidates (off: each search would be a paid call that sends
    # the passages to the service). voyage uses VOYAGE_API_KEY; http any Voyage/Cohere-style /rerank.
    rerank: Literal["off", "voyage", "http"] = "off"
    rerank_model: str | None = None  # voyage: rerank-3-lite
    rerank_base_url: str | None = None  # http: the base URL its /rerank lives under
    rerank_candidates: int = Field(default=30, ge=2, le=200)
    # exact: every vector is scored (a few ms for a project's docs, never misses); ann: an HNSW graph
    # (usearch, the [ann] extra) for very large indexes: sub-millisecond, float16, approximate.
    vector_index: Literal["exact", "ann"] = "exact"
    contextual: bool = False  # Anthropic "contextual retrieval" (small model per chunk)
    max_file_kb: int = 2048
    exclude: list[str] = Field(default_factory=list)


class MemoryConfig(_Model):
    enabled: bool = True
    auto_recall: bool = True
    recall_k: int = 5
    auto_extract: bool = True
    extract_every_turns: int = 4
    core_limit: int = 12  # pinned/high-importance memories placed in the system prompt


class SqlConnection(_Model):
    url: str
    read_only: bool = True
    description: str = ""
    max_rows: int = 200
    timeout_s: float = 30.0


class SqlConfig(_Model):
    connections: dict[str, SqlConnection] = Field(default_factory=dict)


class HookConfig(_Model):
    event: Literal["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]
    command: str
    matcher: str = ""  # regex on tool name (tool events only); empty = all
    timeout_s: float = 30.0
    # What a hook that fails (crashes, times out, exits with a code other than 0 and 2) means:
    # "warn" (default) carries on; "block" makes a PreToolUse/UserPromptSubmit guard fail closed.
    on_error: Literal["warn", "block"] = "warn"
    # PostToolUse: the tool's output before the pack's redaction. Default: as the model sees it, so a hook
    # that logs or forwards its payload keeps the pack's data rules. Opt in only for a hook you trust with it.
    raw_output: bool = False

    @field_validator("matcher")
    @classmethod
    def _valid_regex(cls, v: str) -> str:
        if v:
            try:
                re.compile(v)
            except re.error as e:
                raise ValueError(f"invalid regular expression {v!r}: {e}") from e
        return v


class SubagentConfig(_Model):
    model: str | None = None  # None = same model as the main loop
    effort: Effort = "low"
    max_turns: int = 40
    max_parallel: int = 4


class UiConfig(_Model):
    # "bosun": readable on light and dark terminals (plain text in the terminal's own color, no background).
    # Any Pygments theme name works too; a dark one (monokai) can be unreadable on a light terminal.
    code_theme: str = "bosun"
    verbose: bool = False
    show_thinking: bool = True  # render thinking/progress blocks
    spinner_verbs: list[str] = Field(
        default_factory=lambda: ["Thinking", "Reasoning", "Pondering", "Working", "Considering", "Mulling"]
    )


class McpConfig(_Model):
    enabled: bool = True
    connect_timeout_s: float = 20.0
    call_timeout_s: float = 120.0


class ProviderConfig(_Model):
    """``[providers.<name>]``: adjust a built-in provider or declare an OpenAI-compatible endpoint."""

    kind: Literal["anthropic", "openai"] | None = None  # wire protocol; custom endpoints default to openai
    base_url: str | None = None
    api_key_env: str | None = None  # variable (environment or .env) holding the key; "" = none needed
    headers: dict[str, str] = Field(default_factory=dict)  # values support ${VAR}
    extra_body: dict[str, Any] = Field(default_factory=dict)  # merged into every request body
    default_model: str | None = None
    small_model: str | None = None
    timeout_s: float | None = None
    max_retries: int | None = None
    json_schema: bool | None = None  # supports response_format json_schema
    echo_reasoning: bool | None = None  # needs reasoning_content sent back
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] | None = None
    # Defaults for this provider's models that have no [models.*] entry.
    context_window: int | None = None
    max_output: int | None = None
    vision: bool | None = None


class ModelOverride(_Model):
    """``[models."<id>"]``: add a model to the catalog or correct an entry (prices change often)."""

    provider: str | None = None
    context_window: int | None = None
    max_output: int | None = None
    price_in: float | None = None  # USD per million input tokens
    price_out: float | None = None
    cache_read_mult: float | None = None  # cached input price relative to price_in
    vision: bool | None = None
    reasoning: bool | None = None  # OpenAI-compatible: send reasoning_effort
    thinking: Literal["always", "default_on", "explicit", "budget", "none"] | None = None
    effort_levels: list[Effort] | None = None


class Settings(_Model):
    model: ModelConfig = Field(default_factory=ModelConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    shell: ShellConfig = Field(default_factory=ShellConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    spend: SpendConfig = Field(default_factory=SpendConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    rag: RagConfig = Field(default_factory=RagConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    sql: SqlConfig = Field(default_factory=SqlConfig)
    hooks: list[HookConfig] = Field(default_factory=list)
    subagent: SubagentConfig = Field(default_factory=SubagentConfig)
    ui: UiConfig = Field(default_factory=UiConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    models: dict[str, ModelOverride] = Field(default_factory=dict)
    # The domain pack (bosun.packs) new sessions use: "ops", "finance", "healthcare" or one of your own.
    pack: str | None = None
    # Per-pack consent (``[packs.healthcare] allow_remote = true``). Only ~/.bosun/config.toml may set it.
    packs: dict[str, PackConsent] = Field(default_factory=dict)
    # Redaction kinds applied to tool results and attachments, on top of the pack's (bosun.redact.KINDS).
    redact: list[str] = Field(default_factory=list)
    # Credentials in recognizable formats (private keys, cloud and API tokens, passwords in URLs, bearer
    # tokens) are redacted whatever `redact` lists, so what the agent reads in logs and command output stays
    # out of the provider's hands. Its own setting, so adding kinds to `redact` never drops it.
    redact_credentials: bool = True
    # ``[checks]``: the project's verification commands by name (test = "pytest -q"), for the run_checks
    # tool; they take precedence over the ones bosun detects (bosun.tools.checks).
    checks: dict[str, str] = Field(default_factory=dict)

    @field_validator("checks")
    @classmethod
    def _check_names(cls, v: dict[str, str]) -> dict[str, str]:
        for name, command in v.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
                raise ValueError(f"check name {name!r}: lowercase letters, digits, - and _ (at most 32)")
            if not command.strip():
                raise ValueError(f"check {name!r} has an empty command")
        return v


class ConfigError(Exception):
    pass


_ACCUMULATE = {
    ("permissions", "allow"),
    ("permissions", "deny"),
    ("permissions", "additional_dirs"),
    ("hooks",),
    ("redact",),
}


def _merge(base: dict[str, Any], over: dict[str, Any], path: tuple[str, ...] = ()) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        p = (*path, k)
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v, p)
        elif p in _ACCUMULATE and isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = [*out[k], *(x for x in v if x not in out[k])]
        else:
            out[k] = v
    return out


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        # utf-8-sig: Windows editors may save a byte-order mark, which TOML parsers reject.
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    except UnicodeDecodeError as e:
        raise ConfigError(f"{path}: not UTF-8 text ({e})") from e


Lookup = Callable[[str], "str | None"]

_FALSY = {"", "0", "false", "no", "off"}


def _env_layer(env: Lookup) -> dict[str, Any]:
    layer: dict[str, Any] = {}
    if m := env("BOSUN_MODEL"):
        layer.setdefault("model", {})["name"] = m
    if sm := env("BOSUN_SMALL_MODEL"):
        layer.setdefault("model", {})["small_model"] = sm
    if e := env("BOSUN_EFFORT"):
        layer.setdefault("model", {})["effort"] = e
    if pm := env("BOSUN_PERMISSION_MODE"):
        layer.setdefault("permissions", {})["mode"] = pm
    if pk := env("BOSUN_PACK"):
        layer["pack"] = pk
    if (nb := env("BOSUN_NO_BETAS")) is not None and nb.strip().lower() not in _FALSY:
        layer.setdefault("api", {})["betas"] = False
    return layer


def config_files(project_root: Path) -> list[Path]:
    return [
        bosun_home() / "config.toml",
        project_root / ".bosun" / "config.toml",
        project_root / ".bosun" / "config.local.toml",
    ]


def load_settings(
    project_root: Path,
    overrides: dict[str, Any] | None = None,
    *,
    env: Lookup | None = None,
    trusted: bool | None = None,
    isolated: bool = False,
) -> Settings:
    """``env`` resolves environment variables (default: ``os.environ``; the runtime passes
    :meth:`bosun.credentials.Credentials.get` so ``.env`` files count too). The project's own files
    apply only when it is ``trusted`` (default: as recorded by :mod:`bosun.trust`).

    ``isolated``: built-in defaults and ``overrides`` only; no config file, BOSUN_* variable or saved
    grant. Pack evaluations use it so a scenario measures the same thing on every machine (your
    ``permissions.mode = "bypass"`` or one of your hooks must not change the outcome)."""
    if trusted is None:
        trusted = trust.is_trusted(project_root)
    data: dict[str, Any] = {}
    ceilings: dict[str, list[Any]] = {}
    if not isolated:
        for i, f in enumerate(config_files(project_root) if trusted else config_files(project_root)[:1]):
            layer = _read_toml(f)
            if isinstance(layer.get("spend"), dict):  # a project may lower a ceiling, never raise one
                for k, v in layer["spend"].items():
                    ceilings.setdefault(k, []).append(v)
            for own in ("packs", "sandbox"):  # consent and containment are yours to set, not a repository's
                if i and own in layer:
                    raise ConfigError(f"{f}: [{own}] can only be set in {config_files(project_root)[0]}")
            data = _merge(data, layer)
        data = _merge(data, _env_layer(env or os.environ.get))
        if trusted:
            data = _merge(data, _granted_permissions(project_root))
        for k, values in ceilings.items():
            numbers = [v for v in values if isinstance(v, int | float) and not isinstance(v, bool)]
            if numbers and len(numbers) == len(values):  # (anything else: validation reports it)
                data["spend"][k] = min(numbers)
    if overrides:
        data = _merge(data, overrides)
    try:
        return Settings.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"invalid configuration:\n{e}") from e


# ---------------------------------------------------------------------------
# "Always allow" grants made interactively are machine-written JSON, kept apart
# from the hand-edited TOML so we never rewrite a user's comments/formatting.


def _grants_file(project_root: Path) -> Path:
    return project_root / ".bosun" / "permissions.local.json"


def _granted_permissions(project_root: Path) -> dict[str, Any]:
    f = _grants_file(project_root)
    if f.is_symlink() or not f.is_file():  # (a linked grants file grants nothing)
        return {}
    try:
        allow = json.loads(f.read_text(encoding="utf-8-sig")).get("allow", [])
        return {"permissions": {"allow": [str(r) for r in allow]}}
    except (OSError, ValueError, AttributeError):
        return {}


def persist_allow_rule(project_root: Path, rule: str) -> None:
    from bosun import trust

    was_trusted = trust.real_is_trusted(project_root)  # (this file is part of the trust fingerprint)
    project_state_dir(project_root)
    f = _grants_file(project_root)
    try:
        current = json.loads(f.read_text(encoding="utf-8-sig")) if f.is_file() and not f.is_symlink() else {}
    except (OSError, ValueError):
        current = {}
    previous = current.get("allow", []) if isinstance(current, dict) else []
    allow = list(dict.fromkeys([*(str(r) for r in previous), rule]))
    atomic_write(f, (json.dumps({"allow": allow}, indent=2) + "\n").encode("utf-8"))  # (never through a link)
    if was_trusted:
        trust.repin(project_root)  # bosun's own write doesn't withdraw the trust the user gave


def granted_rules(project_root: Path) -> list[str]:
    """The "always allow" grants saved for this project (``.bosun/permissions.local.json``)."""
    return list(_granted_permissions(project_root).get("permissions", {}).get("allow", []))


def revoke_allow_rule(project_root: Path, rule: str) -> bool:
    """Remove a saved grant; False when it wasn't one (rules from config files are edited there)."""
    from bosun import trust

    current = granted_rules(project_root)
    if rule not in current:
        return False
    was_trusted = trust.real_is_trusted(project_root)
    project_state_dir(project_root)  # (UnsafePath if .bosun is a link: nothing is written)
    f = _grants_file(project_root)
    atomic_write(
        f, (json.dumps({"allow": [r for r in current if r != rule]}, indent=2) + "\n").encode("utf-8")
    )
    if was_trusted:
        trust.repin(project_root)  # bosun's own write doesn't withdraw the trust the user gave
    return True


_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env(value: str, lookup: Lookup | None = None) -> str:
    """Expand ``${VAR}`` / ``${VAR:-default}``; unknown vars without default stay literal.

    ``lookup`` defaults to ``os.environ``; pass ``Credentials.get`` to include ``.env`` files.
    """
    get = lookup or os.environ.get

    def sub(m: re.Match[str]) -> str:
        var, default = m.group(1), m.group(2)
        found = get(var)
        if found is not None:
            return found
        return default if default is not None else m.group(0)

    return _ENV_REF.sub(sub, value)
