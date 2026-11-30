# Architecture audit: triage and fixes (2026-11-30)

This round goes through the High and Medium findings of the architecture audit of `main` at `89a8493`.
Each one was weighed for the setting rein is built for: one developer running it locally, sometimes in a
repository they just cloned, sometimes headless. Findings that matter there were fixed and given
regression tests (`tests/test_audit_fixes.py`). Findings that only apply to a hosted, multi-tenant or
enterprise deployment, or that ask for new products rather than fixes, were left alone, with the reason
given below. One more defect, found while reviewing, was fixed as well.

Result: 665 → 692 tests pass, `ruff check`, `ruff format --check` and `mypy` are clean.

## Fixed

| Finding | What changed |
|---|---|
| Found in review: a bash allow rule covered writing redirections | A rule like `bash(git diff:*)` also auto-approved `git diff >> .git/hooks/pre-commit`, and `bash(npm test:*)` approved `npm test > ../x`. The lexer flagged these as writes, but rule subjects drop redirections. Now a command that writes a file through a redirection matches no patterned allow rule (a bare `bash` grant still does, deny rules still apply) and is offered no "don't ask again" rule (`tools/shell.py`). |
| H-02: trust was bound to a path | Trust now pins a SHA-256 of the trust-sensitive files (`.rein/config*.toml`, `.rein/permissions.local.json`, `.mcp.json`, `.rein/mcp.json`, `.env`). After a `git pull` or branch switch that changes any of them, the project counts as untrusted again. The interactive start then says the configuration changed and asks again. rein's own writes to the grants file re-pin, but only when the project was still trusted. Older `trusted.json` entries are pinned on first use (`trust.py`, `config.py`, `cli.py`). |
| H-03: credentials in child environments | Commands auto-approved as read-only run without credential-like variables (`*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*API_KEY*`, `AWS_*_KEY*`, `SSH_AUTH_SOCK`, `KUBECONFIG`, ...). They need none, so this shuts the classifier-gap exfiltration path. Commands the user approves keep their environment, because `gh pr create` or `aws s3 ls` need it, but provider keys are still removed. Hooks no longer inherit provider keys either. New `shell.scrub_env_extra` patterns apply to both commands and hooks. MCP stdio servers already get the MCP SDK's minimal default environment (`procutil.py`, `shell.py`, `hooks.py`, `runtime.py`). |
| M-01: new secret files were 0644 | `write_file` creates a new `.env`, key or credentials file as owner-only (0600 & ~umask). Existing files keep their mode (`tools/fs.py`). |
| M-02: RAG could index outside the project | Configured paths that resolve outside the project (absolute, `..`, or a symlinked directory a repository ships) are skipped and reported. `rag.allow_outside_project = true` opts in (`rag/knowledge.py`). |
| M-03: read-only SQL was not enforced on most backends | Reads auto-run only where the database enforces read-only (SQLite, PostgreSQL, MySQL/MariaDB). Elsewhere (DuckDB's `read_csv('/any/file')`, MSSQL, Snowflake, ...) reads ask, and `sql_query(<conn>:read)` grants them (`tools/sql.py`). |
| M-04: security hooks failed open | New per-hook `on_error = "block"`. With it, a PreToolUse or UserPromptSubmit hook that crashes, times out, exits with an unexpected code or prints unreadable JSON blocks the action. The default stays `"warn"`, so existing hooks behave as before (`core/hooks.py`, `config.py`). |
| M-10: memory `update()` skipped the secret filter | The content validation (non-empty, not secret-like) runs on every write path (`memory/store.py`). |
| M-11: failed extraction advanced the memory cursor | The cursor moves only after a successful extraction. Overlapping extractions for one session no longer run twice over the same turns (`runtime.py`). |
| M-13: two processes on one session | `append` checks that the stored transcript ends where the in-memory one does. A second terminal that resumed the same session now gets a clear `SessionConflict` instead of a primary-key crash or a diverging transcript, and the in-memory transcript is rolled back (`core/session.py`). |

## Not changed, and why

| Finding | Reason |
|---|---|
| H-01: no OS sandbox | This is a real limit, and the README says so: the classifier is not a sandbox. Fixing it means a new execution plane (containers or VMs, network policy, a credential broker). That is a product decision, not a patch, and it would change how a local CLI is installed and used. The practical risk in local use (an auto-approved command that executes more than it seems) is what the redirect fix and the credential scrub reduce. Run rein in a container or VM for unattended work on untrusted code. |
| M-05: MCP trust is server-wide | `trust = true` is an explicit opt-in the user writes. Without it every MCP tool asks, and per-tool allow and deny rules (`mcp__server__tool`) already give finer control. Changes to `.mcp.json` now also withdraw project trust (H-02). |
| M-06: `readOnlyHint` drives concurrency | The hint grants no permission. It only lets calls that the model issued together in one turn run in parallel, and the model cannot have made them depend on each other's results. The remaining effect is a rare ordering race on a mislabelled server, while dropping the hint would make every MCP read serial. |
| M-07: no MCP OAuth client | A missing feature, not a defect. Static headers (with `${VAR}` expansion) work for the token-based servers developers use. |
| M-08: no taint tracking | An open research problem with no deterministic fix that keeps an agent useful. The layers that matter are already in place: approval for side effects, the trust gate, and now credential scrubbing. |
| M-09: automatic memory can be poisoned | The extractor never sees tool results, only user and assistant prose (`render_excerpt`), so injected tool output cannot reach memory directly. Secrets are filtered on every write path (M-10), and memories can be listed and deleted. Provenance and review workflows are a feature for later. |
| M-12: remote embeddings when a key is set | Remote embeddings are used only when the user puts a `VOYAGE_API_KEY` in their environment and sets `rag.paths`, which is a deliberate choice. `rein.example.toml` documents the order (`embeddings = "auto"`: voyage > fastembed > BM25), and `embeddings = "fastembed"`/`"none"` keeps everything local. Indexing is now also confined to the project (M-02). |
| M-14: multi-tenant model | Out of scope for a single-user CLI, as the audit itself notes. |
| M-15 / M-16: task evals, live contract tests | Worth having, but they are test infrastructure that needs provider keys and a benchmark set. They are not code defects. |
| M-17: no lockfile | rein is a library and CLI installed into users' environments. Open ranges plus CI on three OSes against current releases is the usual choice for that. A hash-pinned lockfile belongs with a release pipeline, if one is added. |
