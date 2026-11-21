"""API keys from the environment and .env files; model routing and catalog overrides."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from rein import models
from rein.config import load_settings
from rein.credentials import Credentials, git_ignores, mask, parse_dotenv, remove_user_key, save_user_key
from rein.models import get_model
from rein.providers import route, split_provider
from rein.runtime import Runtime, configure_models

from .conftest import write_config


@pytest.fixture(autouse=True)
def reset_catalog():
    yield
    models.configure()  # overrides are process-wide; don't leak them into other tests


def test_parse_dotenv_syntax():
    text = """
# comment
export OPENAI_API_KEY=sk-abc   # inline comment
DEEPSEEK_API_KEY='sk-#not-a-comment'
QUOTED="line1\\nline2 \\"q\\" $not_expanded_escape \\$X"
MULTI="first
second"
EMPTY=
SPACED = spaced value
REF=${OPENAI_API_KEY}-suffix
DEFAULT=${MISSING:-fallback}
not a valid line
1BAD=x
"""
    values, issues = parse_dotenv(text, lookup=lambda n: None)
    assert values["OPENAI_API_KEY"] == "sk-abc"
    assert values["DEEPSEEK_API_KEY"] == "sk-#not-a-comment"
    assert values["QUOTED"] == 'line1\nline2 "q" $not_expanded_escape $X'
    assert values["MULTI"] == "first\nsecond"
    assert values["EMPTY"] == ""
    assert values["SPACED"] == "spaced value"
    assert values["REF"] == "sk-abc-suffix"
    assert values["DEFAULT"] == "fallback"
    assert [i.line for i in issues] == [12, 13]  # "not a valid line", "1BAD=x"


def test_lookup_order_and_no_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "p"
    project.mkdir()
    (project / ".env").write_text("OPENAI_API_KEY=from-project\nGEMINI_API_KEY=gem-project\n")
    user = tmp_path / "user.env"
    user.write_text("OPENAI_API_KEY=from-user\nDEEPSEEK_API_KEY=ds-user\n")
    env = {"GEMINI_API_KEY": "gem-env"}
    c = Credentials(environ=env, files=[project / ".env", user])
    assert c.get("GEMINI_API_KEY") == "gem-env"  # the environment always wins
    assert c.get("OPENAI_API_KEY") == "from-project"  # project before user
    assert c.get("DEEPSEEK_API_KEY") == "ds-user"
    assert c.source("OPENAI_API_KEY") == str((project / ".env").resolve())
    assert c.source("GEMINI_API_KEY") == "environment"
    assert c.get("NOPE") is None and c.source("NOPE") is None
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert "DEEPSEEK_API_KEY" not in os.environ  # values are never exported


def test_mask_never_reveals_a_usable_key():
    assert mask("sk-proj-abcdefghijklmnop1234") == "sk-…1234"
    assert mask("short") == "••••" and mask(None) == "(empty)"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_save_user_key_is_private_and_preserves_other_lines(rein_home: Path):
    env_file = rein_home / ".env"
    env_file.write_text("# my keys\nOPENAI_API_KEY='old'\nOTHER=1\n")
    path = save_user_key("OPENAI_API_KEY", " sk-new-value-123456 \n")
    assert path == env_file
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == "# my keys\nOPENAI_API_KEY='sk-new-value-123456'\nOTHER=1\n"
    save_user_key("DEEPSEEK_API_KEY", "it's-quoted")
    assert Credentials(environ={}, files=[path]).get("DEEPSEEK_API_KEY") == "it's-quoted"
    assert remove_user_key("OPENAI_API_KEY") and not remove_user_key("OPENAI_API_KEY")
    assert "OPENAI_API_KEY" not in path.read_text()
    with pytest.raises(ValueError):
        save_user_key("OPENAI_API_KEY", "   ")


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_insecure_env_file_is_reported(tmp_path: Path):
    f = tmp_path / ".env"
    f.write_text("OPENAI_API_KEY=sk-x\n")
    f.chmod(0o644)
    assert Credentials(environ={}, files=[f]).insecure_files() == [f.resolve()]
    f.chmod(0o600)
    assert Credentials(environ={}, files=[f]).insecure_files() == []


def test_git_ignore_check(tmp_path: Path):
    assert git_ignores(tmp_path, ".env") is None  # not a repository
    (tmp_path / ".git").mkdir()
    assert git_ignores(tmp_path, ".env") is False
    (tmp_path / ".gitignore").write_text(".env\n")
    assert git_ignores(tmp_path, ".env") is True


async def test_settings_and_keys_come_from_project_env(project: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("REIN_MODEL", raising=False)
    (project / ".env").write_text("REIN_MODEL=deepseek-flash\nDEEPSEEK_API_KEY=sk-dotenv-1234567890\n")
    rt = await Runtime.create(cwd=project, persist=False, start_mcp=False)
    try:
        assert rt.settings.model.name == "deepseek-flash"
        status = rt.key_status("deepseek-flash")
        assert status is not None and status.ok and status.source == str((project / ".env").resolve())
        assert rt.small_model() == "deepseek-flash"
        assert "DEEPSEEK_API_KEY" not in os.environ
    finally:
        await rt.aclose()


def test_rein_no_betas_parses_booleans(project: Path):
    assert load_settings(project, env={"REIN_NO_BETAS": "1"}.get).api.betas is False
    assert load_settings(project, env={"REIN_NO_BETAS": "0"}.get).api.betas is True
    assert load_settings(project, env={}.get).api.betas is True


def test_invalid_hook_matcher_is_a_config_error(project: Path):
    from rein.config import ConfigError

    write_config(project, '[[hooks]]\nevent = "PreToolUse"\ncommand = "true"\nmatcher = "(unclosed"\n')
    with pytest.raises(ConfigError, match="invalid regular expression"):
        load_settings(project)


# ----------------------------------------------------------------------------- routing & catalog


@pytest.mark.parametrize(
    ("model", "provider", "api_model"),
    [
        ("claude-opus-5-5", "anthropic", "claude-opus-5-5"),
        ("gpt-5.4-mini", "openai", "gpt-5.4-mini"),
        ("o4-mini", "openai", "o4-mini"),
        ("gemini-3.8-flash", "gemini", "gemini-3.8-flash"),
        ("deepseek-flash", "deepseek", "deepseek-flash"),
        ("deepseek/deepseek-flash", "deepseek", "deepseek-flash"),
        ("openrouter/anthropic/claude-opus-5-5", "openrouter", "anthropic/claude-opus-5-5"),
        ("ollama/qwen3-coder", "ollama", "qwen3-coder"),
        ("some-unknown-model", "anthropic", "some-unknown-model"),
        ("vendor/thing", "anthropic", "vendor/thing"),  # unknown prefix: not a provider
    ],
)
def test_routing(model: str, provider: str, api_model: str):
    r = route(model)
    assert (r.provider.name, r.model) == (provider, api_model)


def test_catalog_lookups_and_defaults():
    assert get_model("claude-opus-5-5-20261101").id == "claude-opus-5-5-20261101"
    assert (
        get_model("claude-opus-5-5-20261101").price_in == get_model("claude-opus-5-5").price_in
    )  # longest prefix
    assert get_model("gpt-5.4-mini-2026-03-17").price_in == get_model("gpt-5.4-mini").price_in
    assert get_model("deepseek-v4-flash").price_in == get_model("deepseek-flash").price_in
    unknown = get_model("ollama/qwen3")
    assert (unknown.provider, unknown.context_window, unknown.vision, unknown.priced) == (
        "ollama",
        32_768,
        False,
        False,
    )
    assert (
        unknown.cost(input_tokens=10**6, output_tokens=10**6) == 0.0
    )  # unknown price: $0, flagged elsewhere
    claude_unknown = get_model("claude-future-9")
    assert claude_unknown.provider == "anthropic" and not claude_unknown.known and not claude_unknown.priced
    compat = get_model("gemini-3.8-flash")
    assert not (compat.system_messages or compat.compaction or compat.context_editing or compat.web_tools)
    assert split_provider("openrouter/x/y") == ("openrouter", "x/y")


def test_config_overrides_and_custom_providers(project: Path):
    write_config(
        project,
        """
[providers.local]
base_url = "http://localhost:8080/v1"
context_window = 16000
[models."gpt-6.1-sol"]
provider = "openai"
context_window = 400000
price_in = 1.0
price_out = 6.0
[models."deepseek-flash"]
price_in = 0.15
""",
    )
    settings = load_settings(project)
    configure_models(settings)
    sol = get_model("gpt-6.1-sol")
    assert (sol.provider, sol.context_window, sol.priced, sol.known) == ("openai", 400_000, True, True)
    assert sol.cost(input_tokens=1_000_000, output_tokens=0) == pytest.approx(1.0)
    assert get_model("deepseek-flash").price_in == 0.15  # corrects a built-in entry
    local = get_model("local/llama3")
    assert (local.provider, local.context_window) == ("local", 16_000)
    r = route("local/llama3", settings)
    assert (r.provider.kind, r.provider.base_url, r.model) == ("openai", "http://localhost:8080/v1", "llama3")


async def test_small_model_follows_the_main_provider(project: Path):
    rt = await Runtime.create(
        cwd=project, persist=False, start_mcp=False, overrides={"model": {"name": "gpt-5.4-mini"}}
    )
    try:
        assert rt.small_model() == "gpt-5.4-nano"
        assert rt.small_model("gemini-3.8-flash") == "gemini-3.5-flash-lite"
        assert rt.small_model("claude-opus-5-5") == "claude-haiku-5-5"
        assert rt.small_model("ollama/llama3") == "ollama/llama3"  # no cheaper sibling known: same model
    finally:
        await rt.aclose()
    rt = await Runtime.create(
        cwd=project, persist=False, start_mcp=False, overrides={"model": {"small_model": "deepseek-flash"}}
    )
    try:
        assert rt.small_model("claude-opus-5-5") == "deepseek-flash"  # explicit wins
    finally:
        await rt.aclose()


# ----------------------------------------------------------------------------- CLI


def _rein(
    args: list[str], env: dict[str, str], cwd: Path, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "rein", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        timeout=60,
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_cli_keys_set_list_unset(project: Path, rein_home: Path):
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_AUTH_TOKEN"))}
    env["REIN_HOME"] = str(rein_home)
    r = _rein(["keys", "set", "deepseek"], env, project, stdin="sk-cli-secret-abcdef123456\n")
    assert r.returncode == 0, r.stderr
    f = rein_home / ".env"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert "DEEPSEEK_API_KEY='sk-cli-secret-abcdef123456'" in f.read_text()
    r = _rein(["keys"], env, project)
    assert r.returncode == 0
    assert "deepseek" in r.stdout and "sk-…3456" in r.stdout
    assert "sk-cli-secret-abcdef123456" not in r.stdout  # never printed in full
    r = _rein(["keys", "unset", "deepseek"], env, project)
    assert r.returncode == 0 and "DEEPSEEK_API_KEY" not in f.read_text()
    r = _rein(["keys", "set", "nonsense-provider"], env, project, stdin="x\n")
    assert r.returncode == 2
