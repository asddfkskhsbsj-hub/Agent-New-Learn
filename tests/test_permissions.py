"""The permission engine: rules, modes, grants and what always asks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bosun.config import Settings, load_settings
from bosun.core.permissions import Decision, PermissionCheck, PermissionEngine, Rule, _path_matches
from bosun.tools.base import Tool
from bosun.tools.fs import (
    EditFile,
    Glob,
    GlobInput,
    ReadFile,
    WriteFile,
    WriteFileInput,
)
from bosun.tools.shell import Bash

from .conftest import (
    tool_ctx,
)


@pytest.mark.parametrize(
    ("rule", "subject", "kind", "expected"),
    [
        ("bash(git diff:*)", "git diff --stat", "command", True),
        ("bash(git diff:*)", "git diff", "command", True),
        ("bash(git diff:*)", "git difftool", "command", False),
        ("bash(npm test)", "npm  test", "command", True),
        ("bash(npm test)", "npm test --watch", "command", False),
        ("bash", "rm -rf x", "command", True),
        ("web_fetch(domain:example.com)", "docs.example.com", "domain", True),
        ("web_fetch(domain:example.com)", "example.com.evil.io", "domain", False),
        ("mcp__github__*", None, "literal", True),
    ],
)
def test_rule_matching(rule, subject, kind, expected, tmp_path):
    name = rule.split("(")[0] if not rule.startswith("mcp") else "mcp__github__create_issue"
    assert Rule.parse(rule).matches(name, kind, subject, tmp_path) is expected


def test_path_rules(tmp_path):
    r = Rule.parse("edit_file(src/**)")
    assert r.matches("edit_file", "path", str(tmp_path / "src" / "a" / "b.py"), tmp_path)
    assert not r.matches("edit_file", "path", str(tmp_path / "tests" / "b.py"), tmp_path)
    assert not r.matches("edit_file", "path", "/etc/passwd", tmp_path)


def test_bash_compound_commands_need_every_part_allowed(tmp_path):
    s = Settings.model_validate({"permissions": {"allow": ["bash(npm test:*)"]}})
    eng = PermissionEngine(s, tmp_path, persist=False)
    bash, ctx = Bash(), tool_ctx(tmp_path, s, engine=eng)
    ev = lambda cmd: eng.evaluate(bash, bash.Input(command=cmd), ctx).decision  # noqa: E731
    assert ev("git status && ls -la") is Decision.ALLOW  # provably read-only
    assert ev("npm test -- --ci") is Decision.ALLOW  # allow rule
    assert ev("npm test && npm publish") is Decision.ASK  # one part not covered
    assert ev("echo hi > out.txt") is Decision.ASK  # redirection writes a file
    assert ev("cat $(which python)") is Decision.ASK  # substitution: judged as a whole


def test_deny_beats_allow_and_modes(tmp_path):
    s = Settings.model_validate({"permissions": {"allow": ["bash"], "deny": ["bash(git push:*)"]}})
    eng = PermissionEngine(s, tmp_path, persist=False)
    bash, ctx = Bash(), tool_ctx(tmp_path, s, engine=eng)
    assert eng.evaluate(bash, bash.Input(command="git push origin main"), ctx).decision is Decision.DENY
    assert eng.evaluate(bash, bash.Input(command="make build"), ctx).decision is Decision.ALLOW
    eng.mode = "plan"
    assert eng.evaluate(bash, bash.Input(command="ls"), ctx).decision is Decision.ALLOW  # read-only call
    assert eng.evaluate(bash, bash.Input(command="make build"), ctx).decision is Decision.DENY
    eng.mode = "bypass"
    assert eng.evaluate(bash, bash.Input(command="make build"), ctx).decision is Decision.ALLOW
    assert (
        eng.evaluate(bash, bash.Input(command="git push"), ctx).decision is Decision.DENY
    )  # deny still wins


def test_accept_edits_only_inside_workspace(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("x\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("x\n")
    s = Settings()
    eng = PermissionEngine(s, root, persist=False)
    eng.mode = "accept-edits"
    edit, ctx = EditFile(), tool_ctx(root, s, engine=eng)
    ctx.files.record(root / "a.txt")
    ctx.files.record(outside)
    inside = eng.evaluate(edit, edit.Input(path="a.txt", old_string="x", new_string="y"), ctx)
    out = eng.evaluate(edit, edit.Input(path=str(outside), old_string="x", new_string="y"), ctx)
    assert inside.decision is Decision.ALLOW
    assert out.decision is Decision.ASK and out.warning


def test_reads_outside_workspace_and_secrets_ask(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / ".env").write_text("TOKEN=1")
    eng = PermissionEngine(Settings(), root, persist=False)
    read, ctx = ReadFile(), tool_ctx(root, engine=eng)
    assert eng.evaluate(read, read.Input(path=".env"), ctx).decision is Decision.ASK
    assert eng.evaluate(read, read.Input(path="/etc/hostname"), ctx).decision is Decision.ASK
    (root / "ok.txt").write_text("x")
    assert eng.evaluate(read, read.Input(path="ok.txt"), ctx).decision is Decision.ALLOW


def test_grants_persist_and_mode_grant(tmp_path):
    eng = PermissionEngine(Settings(), tmp_path, persist=True)
    eng.grant("bash(make test:*)")
    data = json.loads((tmp_path / ".bosun" / "permissions.local.json").read_text())
    assert data == {"allow": ["bash(make test:*)"]}
    assert "bash(make test:*)" in load_settings(tmp_path).permissions.allow
    seen = []
    eng.subscribe(seen.append)
    eng.grant("mode:accept-edits")
    assert eng.mode == "accept-edits" and seen == ["accept-edits"]


def test_invalid_rule_rejected():
    with pytest.raises(ValueError):
        Rule.parse("bad rule (")


@pytest.mark.parametrize(
    "path", [".git/config", ".bosun/config.toml", ".bosun/permissions.local.json", ".mcp.json"]
)
async def test_accept_edits_still_asks_for_config_that_can_run_code(tmp_path: Path, path: str) -> None:
    ctx = tool_ctx(tmp_path, mode="accept-edits")
    check = ctx.permissions.evaluate(WriteFile(), WriteFileInput(path=path, content="x"), ctx)
    assert check.decision is Decision.ASK and check.warning, path
    ok = ctx.permissions.evaluate(WriteFile(), WriteFileInput(path="src/app.py", content="x"), ctx)
    assert ok.decision is Decision.ALLOW


def test_absolute_rules_cover_the_directory_itself(tmp_path: Path) -> None:
    outside = tmp_path / "data"
    assert _path_matches(f"{outside.as_posix()}/**", outside, tmp_path / "proj")
    assert _path_matches(f"{outside.as_posix()}/**", outside / "a" / "b.txt", tmp_path / "proj")
    assert not _path_matches(f"{outside.as_posix()}/**", tmp_path / "database", tmp_path / "proj")


def test_glob_suggests_a_glob_rule(tmp_path: Path) -> None:
    root, other = tmp_path / "proj", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    check = Glob().permission(GlobInput(pattern="*", path=str(other)), tool_ctx(root))
    assert check.suggest == f"glob({other.as_posix()}/**)"
    engine = PermissionEngine(Settings(permissions={"allow": [check.suggest]}), root, persist=False)
    assert (
        engine.evaluate(Glob(), GlobInput(pattern="*", path=str(other)), tool_ctx(root)).decision
        is Decision.ALLOW
    )


def test_a_call_that_must_always_ask_skips_no_prompt_but_deny_still_wins(tmp_path: Path) -> None:
    class Policy(Tool):
        name = "policy_tool"
        description = "d"

        def permission(self, args: Any, ctx: Any) -> PermissionCheck:
            return PermissionCheck(Decision.ASK, warning="stays here", always_ask=True)

    def decide(mode: str = "default", **perms: Any) -> Decision:
        engine = PermissionEngine(Settings(permissions=perms), tmp_path, persist=False)
        engine.mode = mode  # type: ignore[assignment]
        return engine.evaluate(Policy(), None, tool_ctx(tmp_path)).decision

    assert decide() is Decision.ASK
    assert (
        decide(allow=["policy_tool"]) is Decision.ASK
    )  # an allow rule (or an earlier grant) doesn't skip it
    assert decide("bypass") is Decision.ASK
    assert decide("accept-edits") is Decision.ASK
    assert decide(deny=["policy_tool"]) is Decision.DENY
    assert decide("plan") is Decision.DENY  # not read-only
