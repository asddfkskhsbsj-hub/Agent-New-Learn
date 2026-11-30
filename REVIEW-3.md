# Architecture audit: triage and fixes (2026-11-30)

This round goes through the High and Medium findings of the architecture audit of `main` at `89a8493`,
and then through a second review of the resulting branch. Each finding was weighed for the setting rein
is built for: one developer running it locally, sometimes in a repository they just cloned, sometimes
headless. Findings that matter there were fixed and given regression tests (`tests/test_audit_fixes.py`).
Findings that only apply to a hosted, multi-tenant or unattended deployment, or that ask for new products
rather than fixes, were left alone, with the reason given below. Leaving them alone does not mean they
don't exist. It means rein is not fit for those deployments without them, and the README says so under
Limitations.

**Scope of the guarantees.** rein has no OS-level isolation. Approved commands, hooks and MCP servers run
with the user's privileges and can read whatever the user can read on disk. Nothing below makes rein safe
for running untrusted code unattended. Run it in a container or VM for that.

**Verification.** The numbers below were measured in this environment (Linux, Python 3.13): the suite
grew from 665 to 704 tests. The run counted 703 passed and 1 skipped (the skipped test is Windows-only),
and `ruff check`, `ruff format --check` and `mypy` were clean, on the working tree and again on a freshly
unpacked copy of the delivered archive. The GitHub Actions matrix (Ubuntu, Windows and macOS) runs the
same suite. Its result for a commit is on the commit's checks, which report pass or fail but no test
count. The Windows-only DACL test runs only there: it passed on Windows with Python 3.11 and 3.13 at commit a898b27.

## Fixed

| Finding | What changed |
|---|---|
| Found in review: a bash allow rule covered writing redirections | A rule like `bash(git diff:*)` also auto-approved `git diff >> .git/hooks/pre-commit`, and `bash(npm test:*)` approved `npm test > ../x`. The lexer flagged these as writes, but rule subjects drop redirections. Now a command that writes a file through a redirection matches no patterned allow rule (a bare `bash` grant still does, and deny rules still apply), and no "don't ask again" rule is offered for it (`tools/shell.py`). |
| H-02: trust was bound to a path | Trust pins a SHA-256 of the trust-sensitive files (`.rein/config*.toml`, `.rein/permissions.local.json`, `.mcp.json`, `.rein/mcp.json`, `.env`). After a `git pull` or branch switch that changes any of them, the project counts as untrusted again and the interactive start asks again. rein's own writes to the grants file re-pin, but only while the project is still trusted. A record from an older rein (path only) is not trusted until the user confirms it once, because what its files were when it was trusted is unknown (`trust.py`, `config.py`, `cli.py`). |
| H-03: credentials in child environments (partly) | Commands auto-approved as read-only run without credential-like variables (`*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*API_KEY*`, `*ACCESS_KEY*`, `SSH_AUTH_SOCK`, `KUBECONFIG`, ...). They need none, so a gap in the classifier can no longer pass such a variable on. Commands the user approves keep every credential except the provider keys, because `gh pr create` or `aws s3 ls` need them. Hooks lose the provider keys too. `shell.scrub_env_extra` patterns remove more names from both. MCP stdio servers get only the MCP SDK's short default list. This is environment hygiene, not a credential boundary. Credential files on disk stay readable to approved commands, and a credential in an innocently named variable passes. The README's "What child processes can see" table spells this out (`procutil.py`, `shell.py`, `hooks.py`, `runtime.py`). |
| M-01: new secret files were 0644 | `write_file`/`edit_file` create a credentials file (`.env`, a key, `credentials.json`, ...) owner-only. On POSIX that is mode 0600 & ~umask, and existing files keep their mode. On Windows, where `chmod` only sets the read-only flag, the temporary file gets a protected DACL for the current user and SYSTEM, with nothing inherited, before any content is written. The atomic replace carries it over, so an existing credentials file no longer falls back to its folder's ACL when rewritten. If the DACL can't be set, the write fails rather than leaving the file open. A Windows-only test reads the result back with `icacls` (`tools/fs.py`). |
| M-02: RAG could index outside the project | Configured paths that resolve outside the project (absolute, `..`, or a symlinked directory a repository ships) are skipped and reported. `rag.allow_outside_project = true` opts in. This limits what gets indexed, not where indexed text is sent (see M-12) (`rag/knowledge.py`). |
| M-03: read-only SQL was not enforced on most backends | One policy, `read_only_enforced(backend)`, now decides for every path that runs SQL without asking. `sql_query` reads auto-run only where the database itself refuses writes: SQLite (`mode=ro` + `query_only`) and PostgreSQL/MySQL/MariaDB (read-only transactions). Elsewhere (DuckDB's `read_csv('/any/file')`, MSSQL, Snowflake, ...) reads ask, and `sql_query(<conn>:read)` grants them. `sql_schema` still lists tables and samples rows from tables everywhere. It samples a view, which runs the view's defining query, only on those backends (`tools/sql.py`). |
| M-04: security hooks failed open | New per-hook `on_error = "block"`. With it, a PreToolUse or UserPromptSubmit hook blocks the action when it crashes, times out, exits with a code other than 0 and 2, or gives an answer that can't be read: invalid JSON, JSON that isn't an object, or an unknown decision value. Without it, the same failures produce a warning, as before. Claude Code's `hookSpecificOutput.permissionDecision` (`deny`/`allow`/`ask`) is now understood. Before, a ported hook answering `deny` was silently ignored (`core/hooks.py`, `config.py`). |
| M-10: memory `update()` skipped the secret filter | The content checks (non-empty, not secret-like) run on every write path. The secret check is a pattern heuristic and does not catch every credential format (`memory/store.py`). |
| M-11: failed extraction advanced the memory cursor | The cursor moves only after a successful extraction. A second extraction for the same session is skipped while one is running in the same process. That guard is per process, not a cross-process job lock (`runtime.py`). |
| M-13: two processes on one session | Each agent turn holds a database lease on its session from start to finish: model calls, tool runs, appends and state saves. The lease is renewed every 30 s and lapses 90 s after its holder dies (on POSIX, at once when the holder was a process on the same machine that no longer exists). A second process is refused before it runs anything while a turn is in progress, including a tool with side effects. Once the session is free, a copy that fell behind (the other process appended or saved since) is also refused and told to resume again. Appends check both the sequence and the lease. `save_state` is compare-and-swap on a version column, so a stale copy cannot overwrite newer state. Background memory extraction and exit-time saves log or report that conflict instead of crashing. Tested with two connections, two runtimes and a real second process (`core/session.py`, `core/agent.py`, `storage/db.py` migration v2). |

## Not changed, and why

| Finding | Reason |
|---|---|
| H-01: no OS sandbox | A real limit, stated in the README: the classifier is not a sandbox. Fixing it means a new execution plane (containers or VMs, network policy, a credential broker). That is a product decision, not a patch. It is a prerequisite for unattended runs on untrusted code or any shared deployment, and rein should not be used that way until it exists. |
| M-05: MCP trust is server-wide | `trust = true` is an explicit opt-in the user writes. Without it, every MCP tool asks, and per-tool allow and deny rules (`mcp__server__tool`) give finer control. This is not least-privilege authorization, but it is what a user controlling their own servers needs. Changes to `.mcp.json` withdraw project trust (H-02). |
| M-06: `readOnlyHint` drives concurrency | Kept, and the second review's objection was weighed. The hint grants no permission. It only lets calls that the model issued together in one response run in parallel, and those calls cannot depend on each other's results. What remains is an ordering race between two such calls on a server that mislabels a write. Making every MCP read serial would cost latency on every multi-read turn to rule that out. A per-server switch to turn it off would be cheap if a real server misbehaves. |
| M-07: no MCP OAuth client | A missing feature, not a defect. Static headers (with `${VAR}` expansion) work for token-based servers. rein does not claim support for servers that need OAuth discovery, PKCE or token refresh. |
| M-08: no taint tracking | An open problem with no deterministic fix that keeps an agent useful. Retrieved text can still steer the model. What limits the damage is approval for side effects, the trust gate and the credential scrub, not a provenance system. |
| M-09: automatic memory can be poisoned | The extractor sees only user and assistant prose, never tool results (`render_excerpt`). Injected tool output reaches memory only if the assistant restates it. Secrets are filtered on every write path (M-10), and memories can be listed and deleted. Source tracking, review of sensitive memories and rollback are a feature for later. |
| M-12: remote embeddings when a key is set | Remote embeddings are used only when the user has a `VOYAGE_API_KEY` set and configures `rag.paths`. `rein.example.toml` documents the order (`embeddings = "auto"`: voyage > fastembed > BM25), and `embeddings = "fastembed"` or `"none"` keeps everything local. There is no per-path egress policy. |
| M-14: multi-tenant model | Out of scope for a single-user CLI, as the audit notes. A blocker for any shared service. |
| M-15 / M-16: task evals, live contract tests | Worth having, but they are test infrastructure that needs provider keys and a benchmark set, not code fixes. Passing unit tests and CI say nothing about task success or live-API compatibility. |
| M-17: no lockfile | rein is a library and CLI installed into users' environments. Open ranges plus CI on three OSes against current releases is the usual choice for that. A hash-pinned lockfile belongs with a release pipeline, if one is added. |

## Second review: points answered without code

- **`.rein/knowledge.db` outside the fingerprint (5.2).** A tracked-provenance model for the index would
  gain nothing here. A repository that can ship a poisoned index can just as well ship the same text in
  its documentation, which rein indexes and the model reads anyway. The index cannot run code, and
  loading one at all already requires a trusted project. Pinning its digest would make every
  re-index look like a configuration change.
- **"692 tests passed" vs CI (section 2).** Fair. This document now says where each number was measured.
- **Wheel, sdist and clean-install smoke tests (P2).** Not added to CI. The archive check above installs
  the unpacked source into a fresh virtual environment, which covers the delivered artifact but is not a
  release pipeline.
