# Second external review of rein — 2026-11-21

An independent review of rein 0.1.0 as delivered in `rein (1).zip` (108 files), done in a fresh session
with no memory of earlier work. It builds on the first external review (`REVIEW.md`) and judges the code
as it stands now. The runtime target is the owner's machine: **native Windows**, Python 3.11–3.13, with the
package versions from their `pip list` (anthropic 2.11.0, httpx2 2.16.2, mcp 2.3.0, pydantic 2.14.4, rich
15.0.0, prompt_toolkit 3.0.53, SQLAlchemy 2.1.9, sqlglot 30.33.0, numpy 2.4.6).

## Method

- Committed the untouched upload as a git baseline, so every change is a reviewable diff.
- Built environments pinned to the owner's versions on Python 3.13 and 3.11. Baseline: 240 tests pass on
  both, and ruff and mypy are clean.
- Read every source, test, example and documentation file. Checked every Anthropic request field, beta
  header, stream event and exception class against the installed **anthropic 2.11.0** (the first review
  checked 2.12; all names exist in 2.11.0 as well). Checked the MCP client calls against **mcp 2.3.0** and
  the HTTP client calls against **httpx2 2.16.2**.
- Reproduced each suspected defect with a script or a failing test before fixing it.

## Verdict

The core design is still sound: append-only transcript, in-band approvals, explicit stop-reason handling,
feature negotiation, and SQL safety backed by the database. The defects that remain sit at the edges.
The worst is a silent **data-loss** bug in `edit_file` for files that aren't UTF-8. There are also
several ways to **read secrets or files outside the project without approval**, and the shell tool doesn't
work on the owner's platform, native Windows.

## Findings

Severity reflects real-world impact. **High**: data loss, a crossed security boundary, or a core feature
broken on the target platform. **Medium**: a wrong result, or a security weakness that needs an unusual
setup. **Low**: robustness or maintainability.

### High

| ID | Where | Problem and failure scenario |
|---|---|---|
| H1 | `tools/fs.py` | **`edit_file` corrupts every file that isn't UTF-8, and reports success.** Files are decoded with `errors="replace"` and written back as UTF-8, so every undecodable byte becomes U+FFFD. Reproduced: editing line 2 of a Shift-JIS (cp932) file destroyed the Japanese text on line 1. Legacy encodings (cp932, GBK, cp1252) are common on Windows. `write_file` can lose data the same way, by writing back the U+FFFD characters the model saw in `read_file` output. |
| H2 | `tools/shell.py` | **The read-only classifier auto-approves reads of secrets and of files outside the project.** This applies in every mode, including plan mode and sub-agents, which have no approver. Each of these was reproduced as `allow`: `cat $HOME/x` and `cat $HISTFILE` (variables are never expanded, and a token without `/` isn't checked at all); `cat .e*`, `cat .en?`, `grep KEY .*` and `cat .{e,x}nv` (globs and braces slip past the secret-name check); `cd $HOME && cat .bash_history` (a `cd` to a variable counts as staying inside the project); `jq -n env` and `jq -n '$ENV'` (prints the whole environment, the same leak as `printenv`, which was removed in the first review); `date -f FILE` (prints the file's lines inside its error messages). On Windows, `cat 'C:\Users\me\x'` and `..\..\x` skip the path check, and `.ENV` slips past the secret check on case-insensitive file systems. |
| H3 | `tools/shell.py`, `core/hooks.py` | **The bash tool is broken on native Windows.** It runs the command through `cmd.exe` while the model writes bash. `cd` is never tracked, so the working directory never persists. A timeout or interrupt kills only the shell, not its child processes. Output is decoded as UTF-8 only, so the console code page (for example cp932) comes out garbled. Hooks have the same kill problem. |

### Medium

| ID | Where | Problem and failure scenario |
|---|---|---|
| M1 | `tools/fs.py` | **Accept-edits mode can escalate itself.** Edits inside the project are auto-approved, including `.git/config`, where `core.fsmonitor` makes the auto-approved `git status` run any program. The same goes for `.rein/config.toml` and `permissions.local.json` (an allow-all rule for bash, or hooks), and `.mcp.json` (servers start at the next launch). A prompt injection could turn "accept edits" into arbitrary code execution without ever asking. |
| M2 | `core/agent.py`, `ui/app.py` | **A permission mode leaks into other sessions.** Every `Agent` subscribes to the runtime's shared `PermissionEngine` and never unsubscribes. After `/clear` or `/resume`, the stale agents still save the current mode into their own sessions. Example: switch to bypass in session B, and session A gets `permission_mode = "bypass"` saved; `rein -r A` later starts in bypass. |
| M3 | `runtime.py` | **Sub-agents skip the user's `PreToolUse`/`PostToolUse` hooks.** They get an empty `HookManager`, so a policy hook such as `examples/hooks/guard_bash.py` doesn't apply to their shell commands. |
| M4 | `runtime.py` | **Two MCP tools whose names collide after sanitizing crash rein at startup** (`ValueError: duplicate tool name`). Example: a server that offers both `a.b` and `a_b`. |
| M5 | `core/session.py` | **Session ids can collide.** An id is the time to the second plus 4 hex digits. Up to four sub-agents are created in the same second, so a collision is rare but bound to happen over time; when it does, the INSERT fails and the sub-agent crashes. |
| M6 | `core/agent.py` | **An effort change can silently stop applying.** On Claude it travels as a per-message marker, so after `/model` to an OpenAI-compatible model, or after the API rejects per-message effort, the request keeps the old effort while the status line shows the new one. |
| M7 | `core/agent.py`, `core/context.py` | **Compaction that fails is retried on every tool round of the turn,** costing a failing request and a warning each time. Also, overflow recovery sends the oversized window to the summarizer unchanged, so when the window really exceeds the model's context (a small local model, say), recovery can't succeed. |
| M8 | `cli.py` | **Windows headless mode:** piped stdin is ignored (`git diff \| rein -p …` loses the diff), and writing the answer to a redirected stdout can fail with `UnicodeEncodeError` (cp932), crashing at the very end. |
| M9 | many | **Text files are read with the locale codec on Windows** (cp932 on Japanese Windows): `AGENTS.md`/`CLAUDE.md` project instructions, `.gitignore` patterns, custom commands, `.mcp.json`, permission grants. Non-ASCII content is garbled or fails to load. |
| M10 | `core/permissions.py`, `tools/fs.py` | **On Windows, "don't ask again" for a path outside the project never takes effect.** The suggested rule is a Windows path (`C:\…/**`), and the matcher only treats `~` and `/` as absolute. Also, `glob` offered a `grep(...)` rule, which can never match a glob call. |
| M11 | `tools/fs.py`, `ui/app.py` | **Unbounded work.** `read_file` and `@file` read the whole file into memory even with `offset`/`limit` (a multi-GB log). The Python grep fallback (the default on Windows without ripgrep) has no timeout, can't be cancelled, and reads every file whole. |
| M12 | `tools/base.py`, `tools/shell.py` | **`Path.expanduser()` raises `RuntimeError` for `~-`, `~+` and unknown users**, so such a path fails with a confusing internal error instead of a clear verdict. |
| M13 | `llm/anthropic_provider.py` | **A structured-output rejection disables effort for the session.** If the API rejects `output_config.format` (for example the schema of a background request to the small model), the generic `output_config` signature disables `effort` for every model in the process. |

### Low

- SQLite read-only connections build a URI by string concatenation, which breaks for paths containing
  `?`, `#` or `%`.
- The hook payload is UTF-8 with `ensure_ascii=False`, so a Python hook on Windows that reads stdin with the
  locale codec breaks on non-ASCII prompts.
- `/model` keeps the server-side web tools of the session's first model: wrong tool versions for older
  Claude models, and none at all when the session started on a non-Claude model.
- `ProviderRouter.close()` stops at the first backend that fails to close. The OpenAI-compatible provider
  doesn't handle a server that ignores `stream: true` and answers with plain JSON, or `httpx2.DecodingError`.
- Memory extraction fails on JSON wrapped in a code fence (common in JSON mode) and on a top-level array.
- A failed log rollover on Windows (two rein processes share `rein.log`) prints a traceback into the TUI.
- `rein index PATHS` without `[rag]` ignores keys in `.env`, doesn't create `.rein/.gitignore`, and leaks
  the index handle; `rein memory forget abc` exits with a traceback.
- ripgrep's secret-directory exclusions don't match the shared list in `tools/walk.py`.
- The `cwd` marker of the bash tool was appended after the command, so `exit N` or a trailing `\` lost it.
- `PostToolUse` hook feedback is dropped for multi-block results; a permission-mode note scheduled by a
  mid-turn compaction waits until the next user turn.

## Fixes

See "Resolution" below; every fix has a regression test in `tests/test_review2.py` unless noted.

## Resolution

*(filled in after the fixes and the independent review rounds)*
