"""Permission engine.

Evaluation order for a tool call (first match wins):

1. ``deny`` rules (any subject matched) -> deny
2. the tool's own verdict is deny -> deny
3. plan mode and the tool is not read-only -> deny with guidance
4. bypass mode -> allow
5. the tool's own verdict is allow (read-only work inside the workspace, safe
   shell commands, read-only SQL) -> allow
6. ``allow`` rules covering *every* subject -> allow
7. accept-edits mode and the tool only edits files in the workspace -> allow
8. otherwise -> ask the user (or deny in headless runs without an approver)

Rules look like ``tool`` or ``tool(pattern)``; the pattern's meaning depends on
the tool's ``rule_kind``: shell command prefixes (``bash(git diff:*)``),
gitignore-style path globs (``edit_file(src/**)``), domains
(``web_fetch(domain:example.com)``) or literal globs. Tool names accept globs
(``mcp__github__*``).
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pathspec

from bosun.config import PermissionMode, Settings, persist_allow_rule
from bosun.paths import expand_user

if TYPE_CHECKING:
    from bosun.tools.base import Tool, ToolContext


class Decision(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(slots=True)
class PermissionCheck:
    decision: Decision
    subjects: list[str] = field(default_factory=list)  # what rules are matched against
    reason: str = ""
    suggest: str | None = None  # rule offered as "don't ask again"
    warning: str | None = None  # prominent caution (dangerous command, outside workspace)
    title: str = ""
    detail: str = ""
    display: dict[str, Any] | None = None
    read_only: bool = False  # this particular call is read-only (e.g. `git status`)
    deny_subjects: list[str] | None = None  # what deny rules are matched against, when wider than subjects
    # A policy above rules and modes (bosun.residency): this call asks every time, showing the warning. Allow
    # rules, bypass and accept-edits modes and a hook's approval don't skip it; deny rules still refuse it.
    always_ask: bool = False


@dataclass(slots=True)
class ApprovalRequest:
    tool_name: str
    label: str
    title: str
    detail: str = ""
    display: dict[str, Any] | None = None
    warning: str | None = None
    suggest: str | None = None
    kind: Literal["tool", "plan"] = "tool"


@dataclass(slots=True)
class ApprovalResponse:
    choice: Literal["allow_once", "allow_always", "deny"]
    feedback: str | None = None
    mode: PermissionMode | None = None  # plan approval may switch the mode


def describe_rule(rule: str, persist: bool = True) -> str:
    """What an "always allow" choice covers, e.g. "`npm test` commands in this project".

    ``persist``: the grant is saved for the project; otherwise it lasts for this session."""
    if rule == "mode:accept-edits":
        return "edits for the rest of this session"
    scope = "in this project" if persist else "for the rest of this session"
    m = re.match(r"bash\((.*?)(:\*)?\)$", rule)
    if m:
        return f"`{m.group(1)}` commands {scope}"
    return f"`{rule}` {scope}"


_RULE = re.compile(r"^\s*([A-Za-z0-9_\-*?]+)\s*(?:\((.*)\))?\s*$", re.S)


@dataclass(frozen=True, slots=True)
class Rule:
    raw: str
    tool: str
    pattern: str | None

    @staticmethod
    def parse(text: str) -> Rule:
        m = _RULE.match(text)
        if not m:
            raise ValueError(f"invalid permission rule: {text!r}")
        pat = m.group(2)
        return Rule(text.strip(), m.group(1), pat.strip() if pat is not None else None)

    def matches(self, tool_name: str, kind: str, subject: str | None, root: Path) -> bool:
        if not fnmatch.fnmatchcase(tool_name, self.tool):
            return False
        if self.pattern is None or self.pattern in ("", "*"):
            return True
        if subject is None:
            return False
        pat = self.pattern
        if kind == "command":
            subj = " ".join(subject.split())
            if pat.endswith(":*"):
                prefix = " ".join(pat[:-2].split())
                return subj == prefix or subj.startswith(prefix + " ")
            if pat.endswith("*"):
                return subj.startswith(" ".join(pat[:-1].split()))
            return subj == " ".join(pat.split())
        if kind == "path":
            return _path_matches(pat, Path(subject), root)
        if kind == "domain":
            dom = pat.removeprefix("domain:").lower().lstrip("*.")
            host = subject.lower()
            return host == dom or host.endswith("." + dom)
        return fnmatch.fnmatchcase(subject, pat)


def _path_matches(pattern: str, path: Path, root: Path) -> bool:
    expanded = pattern
    if pattern.startswith("~"):
        home = expand_user(pattern)
        if home is None:
            return False
        expanded = str(home)
    if expanded.startswith("//") and os.name != "nt":  # "//abs/path": an absolute path (as in Claude Code)
        expanded = expanded[1:]
    if expanded.startswith("/") or os.path.isabs(expanded):
        # Absolute patterns compare as forward-slash paths; Windows paths case-insensitively.
        pat, subj = expanded.replace("\\", "/"), path.as_posix()
        if os.name == "nt":
            pat, subj = pat.lower(), subj.lower()
        base = pat.removesuffix("/**").rstrip("/")
        return subj == base or fnmatch.fnmatchcase(subj, pat) or fnmatch.fnmatchcase(subj, base + "/**")
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return False
    return pathspec.GitIgnoreSpec.from_lines([pattern]).match_file(rel)


class PermissionEngine:
    def __init__(self, settings: Settings, root: Path, *, persist: bool = True) -> None:
        self.root = root
        self.mode: PermissionMode = settings.permissions.mode
        self.allow = [Rule.parse(r) for r in settings.permissions.allow]
        self.deny = [Rule.parse(r) for r in settings.permissions.deny]
        self.persist = persist
        self._listeners: list[Any] = []

    def subscribe(self, callback: Any) -> None:
        self._listeners.append(callback)

    def unsubscribe(self, callback: Any) -> None:
        self._listeners = [cb for cb in self._listeners if cb != callback]

    def set_mode(self, mode: PermissionMode) -> None:
        if mode == self.mode:
            return
        self.mode = mode
        for cb in self._listeners:
            cb(mode)

    def evaluate(self, tool: Tool, args: Any, ctx: ToolContext) -> PermissionCheck:
        check = tool.permission(args, ctx)
        kind, subjects = tool.rule_kind, check.subjects
        deny_subjects = check.deny_subjects if check.deny_subjects is not None else subjects
        names = (tool.name, tool.rule_name) if tool.rule_name else (tool.name,)

        def matches(r: Rule, subject: str | None) -> bool:
            return any(r.matches(n, kind, subject, self.root) for n in names)

        for r in self.deny:
            hit = matches(r, None) if not deny_subjects else any(matches(r, s) for s in deny_subjects)
            if hit:
                return PermissionCheck(Decision.DENY, reason=f"Denied by permission rule `{r.raw}`.")
        if check.decision is Decision.DENY:
            return check
        if self.mode == "plan" and not (tool.read_only or tool.plan_safe or check.read_only):
            return PermissionCheck(
                Decision.DENY,
                reason="Plan mode is active: only read-only tools may run (to read or search files, use "
                "read_file, grep and glob rather than the shell). Finish researching, then present your plan "
                "with exit_plan_mode and wait for the user's approval.",
            )
        if check.always_ask and check.decision is Decision.ASK:
            return check
        if check.decision is Decision.ALLOW:  # (keeps why: read-only, or the sandbox contains it)
            return PermissionCheck(
                Decision.ALLOW, subjects=subjects, read_only=check.read_only, reason=check.reason
            )
        if self.mode == "bypass":
            return PermissionCheck(Decision.ALLOW, subjects=subjects)
        if subjects:
            if all(any(matches(r, s) for r in self.allow) for s in subjects):
                return PermissionCheck(Decision.ALLOW, subjects=subjects)
        elif any(matches(r, None) for r in self.allow):
            return PermissionCheck(Decision.ALLOW)
        if self.mode == "accept-edits" and tool.edits_files and check.warning is None:
            return PermissionCheck(Decision.ALLOW, subjects=subjects)
        return check

    def grant(self, rule: str) -> None:
        if rule.startswith("mode:"):  # "allow all edits this session" switches the mode instead
            self.set_mode(rule.removeprefix("mode:"))  # type: ignore[arg-type]
            return
        parsed = Rule.parse(rule)
        if parsed not in self.allow:
            self.allow.append(parsed)
        if self.persist:
            persist_allow_rule(self.root, parsed.raw)

    def rules_summary(self) -> dict[str, list[str]]:
        return {"allow": [r.raw for r in self.allow], "deny": [r.raw for r in self.deny]}
