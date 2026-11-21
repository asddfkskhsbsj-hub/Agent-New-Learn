# External review of rein — 2026-11-21

This is an independent review of rein 0.1.0 as delivered (`rein.zip`, 83 files, SHA-256 `f9c5d09e…863e`).
It was done in a fresh session with no memory of how the code was written, so it judges the code on its
own merits. It also covers the two features requested with the review: providers other than Claude, and
API keys from `.env` files.

## Verdict

The architecture is sound and well above typical "agent harness" quality. The core design holds up:
an append-only transcript, in-band approvals, explicit stop-reason handling, layered context management,
and SQL safety backed by the database itself. The baseline claim "128 offline tests pass" is true.
The Anthropic request shapes, which looked exotic, are all real: every beta name and field exists in the
installed `anthropic` 2.12 SDK.

The weak spots were at the edges, where the code trusted its own classification too much:

- the shell "read-only" classifier could be bypassed into executing arbitrary programs without approval;
- secrets could leak through the shell, through grep and through RAG;
- some failure paths left the transcript in a state the API rejects for the rest of the session.

These are fixed, together with the medium findings below. The two requested features are implemented.
Test count: **128 → 240**; mypy errors: **87 → 0**; ruff: clean.

## Method

- Read every source, test, example and documentation file.
- Ran tests, ruff, mypy and pyright on the untouched baseline, which was committed as the first git
  commit so every change is a reviewable diff.
- Checked every Anthropic request field and beta string against the installed SDK, and current
  OpenAI / Gemini / DeepSeek API behaviour against their official documentation through search. Direct
  page fetches were blocked by this environment's network policy.
- Wrote a regression test for each defect that reproduces the failure scenario
  (`tests/test_review_fixes.py`).
- Exercised the real CLI and the TUI in a pseudo-terminal.

## Findings

Severity is about impact in real use: **High** means a security boundary is crossed or a session breaks
for good.

### High

| ID | Where | Problem and failure scenario | Fix |
|---|---|---|---|
| H1 | `tools/shell.py` | **The read-only classifier lets commands run without approval, in plan mode and in sub-agents too.** Any two-token `<program> --help/-h/--version/version` was "read-only": `./evil.sh --help` and `make version` run arbitrary code. In accept-edits mode the model can write a script without approval and then run it this way, so nothing is ever approved. Also auto-approved: `rg --pre=CMD` (runs CMD), GNU sed's `e` command and `w` flag, `sort --compress-program`, `uniq IN OUT` and `tree -o` (both write files), `find -fprint0`, `git -c<k>=<v> status` in its attached form (e.g. via `core.fsmonitor`), `git grep -O<pager>`, `git reflog delete`, and the `>|` redirect, which was not recognised as a write. | Version flags count only for bare program names; per-tool option checks; sed scripts allowed only if they print, delete or substitute; strict git global options; `>|` treated as a write. |
| H2 | `tools/shell.py` | **Secrets readable without approval.** `printenv`, `echo $OPENAI_API_KEY`, `cat .env`, `cat /proc/1/environ`, `ps eww`, `grep -r KEY .` and `cat ~/.ssh/id_rsa` were all "read-only", and the shell inherited every API key. A prompt injection in a file or web page could put keys into the transcript, and from there into the provider's logs. `read_file` asked first; the shell didn't. | `printenv` removed from the safe list; `$…KEY/TOKEN/SECRET…` expansions, secret file names and `/proc/*/environ` need approval; recursive grep, `rg --hidden/-u` and `ps e` need approval. Commands that print file contents now follow `read_file`'s rules (outside the workspace ⇒ ask), with `cd` tracked through the command line. Provider keys are scrubbed from the bash environment (`shell.scrub_env`). |
| H3 | `tools/fs.py`, `rag/` | **Secret files reach the model through search.** The grep tool runs `rg --hidden`, so a `.env` that isn't git-ignored is searched and its lines returned. The chunker treats extensionless files, `.env` included, as prose, so they get indexed and served by `knowledge_search`. | grep excludes secret patterns while walking (an explicit path still asks); the knowledge base never indexes secret-looking files. The pattern list lives in one place (`tools/walk.py`). |
| H4 | `llm/anthropic_provider.py` | **Dead feature negotiation for mid-conversation `system` messages.** The feature was never added to `used`, so if the API or a gateway rejected `role: "system"`, every later request in the session failed. The message is in the append-only transcript, so retrying never helped. | `_request_messages` reports the feature as used, so a rejection switches to `<system-reminder>` text and re-sends. |
| H5 | `core/executor.py`, `core/agent.py` | **One exception corrupts the session.** Only exceptions raised inside `tool.run` became error results. A failure in validation, in a tool's `permission()` (e.g. `PermissionError` reading a file that was `chmod 000`'d after being read), or in the approver escaped the round. That left a `tool_use` without a `tool_result`, and every later request got a 400 until `/clear`. Repair only happened on cancellation. | Every failure in a call's pipeline becomes an error result. The agent also answers dangling calls when a turn dies from any exception, and again at the start of the next turn (for example after a killed process). |
| H6 | `models.py` | **"Conservative defaults" for unknown models were not conservative.** Adaptive thinking and `output_config.effort` were sent to any unknown model, and neither could be negotiated off. An older or unlisted Claude model (e.g. `claude-sonnet-4-5`, end-of-life 2026-11-30 per the SDK) failed on every request. | Thinking and effort are negotiable features. A model that rejects them degrades after one request. |

### Medium

| ID | Problem | Fix |
|---|---|---|
| M1 | Log redaction only covered `record.msg` (not `%`-args, exception text or tracebacks), and only `sk-ant-` and `Bearer` patterns. | Redaction runs on the formatted line, with patterns for Anthropic, OpenAI, DeepSeek, OpenRouter and Google keys, `api_key=`-style pairs and keys in URLs. |
| M2 | A hook timeout killed the shell but not its process group, and a cancelled hook kept running. | The whole group is killed on timeout and on cancellation. |
| M3 | Client-side compaction calls were logged under the agent's purpose ("main"), so `/cost` misattributed them. | Logged as "compaction". |
| M4 | `sql_query` was concurrency-safe for writes, so `UPDATE` and `SELECT` in one response could run in parallel, in either order. | Concurrency is decided per call; writes run alone and in order. |
| M5 | `rm -rf ~/`, `rm -rf /*` and `--no-preserve-root` got no danger warning, and "don't ask again for `rm`" was offered. | Patterns fixed; no standing rule is ever offered for `rm`, `mv`, `dd`, `chmod`, `kill` or `sudo`. |
| M6 | `Runtime.aclose` cancelled background tasks without awaiting them (lost memory writes, pending-task warnings). | Awaited. |
| M7 | The CLI caught every `KeyError` and printed it as a user error, hiding real bugs without a traceback. Subcommands didn't catch `ConfigError`/`AuthError`. | Dedicated `SessionNotFound`; one error handler for all entry points. |
| M8 | The `edit_file` result showed the first occurrence of `new_string` anywhere in the file, not the edited region, so the model could verify the wrong lines. | Anchored at the replacement offset. |
| M9 | Multi-block tool results (MCP) were never truncated, so a large result went into the transcript whole. | Same text budget and spill-to-disk as plain results. |
| M10 | With no Anthropic credentials at all, SDK 2.12 fails at request time with a bare `TypeError`, crashing `rein -p` with a traceback. | Detected when the client is created. The message says where keys can live and which other providers' keys were found. |
| M11 | `small_model` defaulted to `claude-haiku-5-5` whatever the main model, so memory extraction sent conversation excerpts to Anthropic even when the user had chosen another provider (or failed without a key). | Defaults to the main provider's small model. |
| M12 | Token estimates of 3.5 chars/token undercount CJK text roughly 3×, so compaction starts late. | UTF-8-size-based estimate (C speed, about 1 token per CJK character). |
| M13 | Resource and packaging slips: grep's timeout path didn't reap the process, the embeddings HTTP client was never closed, and `httpx2` was imported but not declared as a dependency. | Fixed. |
| M14 | Session prefix lookup used `LIKE` unescaped, so `_`/`%` in an id fragment matched as wildcards. | Escaped. |
| M15 | A hook with an invalid `matcher` regex crashed startup with a traceback; `REIN_NO_BETAS=0` disabled betas. | Validated in config; boolean parsing. |

### Low / maintainability

- 87 mypy errors, mostly noise: methods named `list` shadowing the builtin in annotations, `**dict`
  spreading into dataclasses, missing `Optional` handling. Two real latent bugs were among them: an MCP
  server with `type = "http"` and no `url` crashed deep inside the SDK, and a `None` error log could reach
  `stdio_client`. All 87 are fixed and mypy is configured (`make typecheck`, part of `make check`).
- `examples/commands/review.md` was an unreferenced duplicate; removed.

## Requested features

### Other models: OpenAI, Gemini, DeepSeek (and OpenRouter, Ollama, any OpenAI-compatible server)

- **One Chat Completions provider** (`llm/openai_compat.py`) on `httpx2`, the HTTP client the Anthropic
  SDK already uses, so there is no new dependency. A **router** (`llm/router.py`) picks the backend per
  request from the model id. `/model gemini-3.8-flash` mid-session, a DeepSeek sub-agent, and a cheap
  background model all work.
- Provider quirks are declared as data in `providers.py` and pinned by tests:
  - DeepSeek returns 400 unless `reasoning_content` is sent back once tools are present, so it is stored
    and echoed.
  - Gemini 3 returns 400 unless each tool call's thought signature (`extra_content`) is sent back
    unchanged, so it is stored and echoed.
  - OpenAI's `max_completion_tokens` is used, effort levels are mapped per provider, and
    `finish_reason: "stop"` with tool calls is handled.
- Every parameter a model rejects is negotiated off at runtime, the same way the Anthropic betas
  already were.
- Claude-only features fall back gracefully: client-side compaction, text citations, and no web tools
  (the system prompt no longer advertises them). See the README's capability table.
- Model limits and prices live in the catalog with their source and date; `[models."<id>"]` corrects or
  adds entries; unknown prices are flagged instead of guessed.

### API keys from `.env`

- Lookup order: environment, then `<project>/.env`, then `~/.rein/.env`. Values are passed to clients
  explicitly and **never exported**, so commands the agent runs can't see them.
- `rein keys` lists keys (masked) and where each came from; `rein keys set <provider>` prompts without
  echo and writes `~/.rein/.env` atomically with mode 0600; `rein keys unset` removes a key.
- Warnings when a `.env` is readable by other users or isn't git-ignored. `.env` and `.env.*` are in
  `.gitignore`, and `.env.example` documents the variables.
- `REIN_MODEL` and the other `REIN_*` settings can live in `.env` too.

## What is verified, and what isn't

| Claim | Status |
|---|---|
| Original 128 tests pass; now 240 pass offline; ruff and mypy are clean | Verified here |
| Anthropic request fields and betas exist | Verified against the installed SDK's types |
| OpenAI/Gemini/DeepSeek wire behaviour (DeepSeek reasoning echo rule, Gemini signature location, OpenAI parameters) | From official documentation found through search on 2026-11-21. Implemented to match and pinned by mocked-transport tests, but **not exercised against the live APIs**: this environment had neither keys nor network access to them. |
| Gemini's placeholder signature for history created by another model (`skip_thought_signature_validator`) | From Google's documentation as reported by search; used only when switching to Gemini 3 mid-session |
| Catalog prices | From provider docs on 2026-11-21. Sources disagreed on Gemini 3.8 Flash (pricing page used). Cache-read ratios for OpenAI, Gemini and DeepSeek are stated assumptions. DeepSeek figures are peak-hour (off-peak is half). |
| DeepSeek image input | Not enabled by default (format unverified); configurable |

**Before relying on it:** run `rein doctor`, then one short session per provider you use, ideally one that
calls a tool. That exercises the request shapes that tests can only pin, not prove.

## Recommendations (not implemented)

1. **OpenAI Responses API.** Chat Completions doesn't carry reasoning between tool calls; the Responses
   API with encrypted reasoning items would improve quality and caching on long tool loops with OpenAI
   models. It is worth adding as a second OpenAI `kind` once the Chat Completions path has been used live.
2. **A real sandbox.** The shell classifier is now much stricter, but a parser is not a security
   boundary. For untrusted repositories, run rein in a container or VM, or add an OS-level sandbox
   (bubblewrap/seatbelt) for the bash tool.
3. **CJK full-text search.** SQLite's `unicode61` tokenizer doesn't segment Chinese or Japanese, so
   keyword search in memory and RAG works poorly for CJK text. A `trigram` FTS table (a schema migration)
   would fix it. Vector search is unaffected.
4. **Live contract tests.** A small opt-in test target (`REIN_LIVE=1`) that runs one tool round per
   configured provider would catch API drift that mocked tests can't.
5. **Prices as data.** Consider shipping the catalog as a versioned TOML file that can be updated
   without a release.

## Sources

- DeepSeek: [Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode/), [Models & Pricing](https://api-docs.deepseek.com/quick_start/pricing/), [Chat Completions API](https://api-docs.deepseek.com/api/create-chat-completion/), [JSON Output](https://api-docs.deepseek.com/guides/json_mode/), [Context Caching](https://api-docs.deepseek.com/guides/kv_cache/), [V4.1-Flash release](https://api-docs.deepseek.com/news/news260910/)
- Gemini: [OpenAI compatibility](https://ai.google.dev/gemini-api/docs/openai), [Thought signatures](https://ai.google.dev/gemini-api/docs/generate-content/thought-signatures), [Gemini 3 developer guide](https://ai.google.dev/gemini-api/docs/gemini-3), [Models](https://ai.google.dev/gemini-api/docs/models), [Pricing](https://ai.google.dev/gemini-api/docs/pricing), [Gemini 3.8 Flash](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash), [Gemini 3.5 Flash-Lite](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite)
- OpenAI: [Create chat completion](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create), [GPT-5.4 mini](https://developers.openai.com/api/docs/models/gpt-5.4-mini), [GPT-5.4 nano](https://developers.openai.com/api/docs/models/gpt-5.4-nano), [GPT-5.4](https://developers.openai.com/api/docs/models/gpt-5.4)
