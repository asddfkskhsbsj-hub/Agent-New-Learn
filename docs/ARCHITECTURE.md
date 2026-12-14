# Bosun architecture

This document explains how Bosun is put together and, more importantly, why. It assumes you have read the
README's overview.

## Principles

The points where this harness deliberately differs from a textbook agent loop.

1. **The harness owns the loop, the SDK owns the wire.** Streaming accumulation, typed errors and request
   serialization come from the SDK's `beta.messages.stream()` helper; the loop, approvals, context policy
   and rendering are Bosun's. No agent framework sits in between.
2. **The transcript is append-only.** On current Claude models, editing an earlier turn (deleting old tool
   results, rebuilding the system prompt, keep-tail compaction) invalidates later thinking blocks and the
   prompt cache. So the system prompt and tool list are frozen per session (and replayed byte-for-byte on
   resume), mode/date/effort changes are *appended* as mid-conversation system messages, reminders are
   text blocks after tool results, history repairs are appends, and pruning happens server-side.
3. **Server-side features first, local fallbacks second.** Compaction, tool-result clearing, refusal
   fallbacks, web search/fetch and citations are API features; Bosun uses them and degrades gracefully.
4. **Feature negotiation instead of hard failures.** If the API (or a gateway in front of it) rejects a
   beta feature with a 400 that names it, that feature is switched off for the session and the request is
   re-sent; only features actually sent are considered, and each can be disabled once.
5. **Approvals travel in-band.** Tools run in a task separate from the UI; a permission request is queued
   behind the events emitted before it and resolved by the event pump, so prompts always appear in order
   and nothing prints over an open dialog.
6. **Defense in depth where it matters.** SQL is checked by a parser *and* enforced read-only by the
   database; shell commands are classified per simple command and killed as a process group; file edits
   check staleness; secrets are protected on read, in memory and in logs.
7. **SQLite everywhere.** Sessions, usage, memory and the knowledge index are single files (WAL mode,
   versioned migrations): no services to run, easy to inspect, easy to delete.

## 1. Layers

```text
frontends      ui/ (interactive TUI) · web/ (browser, `bosun web`) · cli.py (headless) · your code
                 │ consume an async iterator of typed events (core/events.py)
                 │ provide an approver callback for permission prompts
core           Agent (loop) ── ContextManager ── ToolExecutor ── PermissionEngine ── HookManager
                 │                                   │
providers      llm/router.py → anthropic_provider.py (SDK) · openai_compat.py (Chat Completions)
                 │   providers.py (profiles, routing) · credentials.py (keys from env / .env)
                 │                                   tools/ (fs, shell, sql, knowledge, memory, task, mcp…)
                 │                                   │
storage        storage/db.py: ~/.bosun/state.db (sessions, usage, memory) · .bosun/knowledge.db (RAG)
composition    runtime.py builds all of the above from config.py
```

The core never prints and never reads the keyboard. Everything observable is an `Event`; the only two-way
interaction (approval) is an injected `approver` coroutine. That is what makes the same loop usable from the
TUI, from `bosun -p`, from tests, and from other programs. The browser frontend (`web/`) is a second consumer
of the same two seams: its controller forwards events to every open tab over Server-Sent Events and resolves
approvals from a POST, and a tab that (re)connects gets the stored transcript replayed as the same events, so
the page has one rendering path for live and past turns.

## 2. A turn, end to end

```mermaid
sequenceDiagram
    participant U as UI / caller
    participant A as Agent.run
    participant C as ContextManager
    participant P as Provider (SDK stream)
    participant X as ToolExecutor
    U->>A: prompt
    A->>A: UserPromptSubmit hooks · recall memories
    A->>C: should_compact()? (turn boundary)
    A->>A: append user turn (+ pending system messages)
    loop until end_turn / refusal / limits
        A->>P: request(system, tools, window, betas…)
        P-->>U: TextDelta / Thinking / ToolCallStreaming … (streamed)
        P-->>A: final message (usage, stop_reason)
        A->>A: sanitize (fallback rule) · append assistant turn · record usage
        alt stop_reason = tool_use
            A->>X: run calls (parallel batches)
            X-->>U: ToolCallReady / Progress / Finished, approvals in-band
            A->>A: append one user turn with every tool_result (+ reminders)
        else pause_turn
            A->>P: resend as-is
        else max_tokens / context exceeded
            A->>A: answer truncated calls with errors · continue or compact
        else end_turn
            A->>A: Stop hooks may request another round
        end
    end
    A-->>U: TurnEnded (stop reason, cost, duration)
```

## 3. Transcript invariants

The transcript is a list of Messages-API dicts persisted row by row. Four invariants hold at all times
(`core/messages.validate_history` checks the structural ones and the tests assert it after every scenario):

1. **Append-only.** Current Claude models bind each thinking block's signature to the exact conversation
   prefix that produced it (system prompt, tool set, every earlier message). Editing anything earlier
   invalidates later thinking blocks and, separately, the prompt cache. Bosun therefore never edits:
   - the system prompt and tool definitions are frozen at the session's first request and stored with the
     session, so `--resume` replays them byte for byte even if `AGENTS.md` changed since;
   - operator changes (permission mode, effort, a new day) are appended as `role: "system"` messages right
     after the next user turn; models without mid-conversation system messages get the same text as a
     `<system-reminder>` block, transformed at request time only;
   - per-turn reminders are text blocks after the tool results of the turn they belong to, never deleted;
   - "repairs" are appends: a tool call interrupted by the user is answered with an error result.
   The provider still sends `thinking.block_binding.prefix_mismatch_behavior` (`drop_block` by default) so
   an unexpected edit degrades instead of failing; a mismatch 400 switches the session to `drop_block`, or
   strips thinking from requests as a last resort.
2. **Every `tool_use` is answered in the very next user message**, with all results of a round in one
   message and `tool_result` blocks first. This holds for unknown tools, invalid input, denials,
   hook blocks, truncated calls and interrupts.
3. **System messages are followed by an assistant turn or are last.** If a turn produced no reply
   (refusal, error, interrupt), a placeholder assistant turn is appended before the next user message.
4. **Fallback echo rule.** After a mid-stream server-side fallback, thinking/tool_use blocks before the
   last `fallback` block belong to the declined attempt: they are dropped from the stored message and
   never executed. The `fallback` block stays in place (the API validates thinking around it).

## 4. Request layout and caching

```text
tools[]  (name-sorted, frozen per session) ─────────────┐
system[0] static core prompt            ◆ breakpoint 1  │ cached across sessions and projects
system[1] session context               ◆ breakpoint 2  │ cached for the session
          (environment, AGENTS.md, core memories, resources)
messages  … history … newest turn       ◆ automatic (top-level cache_control)
```

Render order is tools → system → messages, so breakpoint 1 caches the tool list plus the static prompt.
Nothing volatile lives in the prefix: no timestamps (the session date is fixed at creation), deterministic
tool ordering, no conditional sections that change mid-session. Effort changes use a per-message
`output_config` system message so the messages cache survives; switching models is the one change with no
cache-preserving form. With `api.cache_ttl = "1h"` both explicit breakpoints and the automatic one use
the 1-hour TTL (longer TTLs must come first).

### Spend ceilings

`bosun/spend.py` sums `usage_log.cost_usd` (indexed by time since migration v7): a session with its
sub-agents (`parent_id`), or every row since local midnight or the first of the month. `Agent._loop` checks
before each model call, compaction included, and stops the turn the way `context.max_turns` does (a
`Notice`, stop reason `spend_limit`, nothing appended, so every `tool_use` already has its result); the
router's guard, chained after the residency guard, refuses every other request once a daily or monthly
ceiling is reached, because those requests belong to no session the loop can check. Ceilings are read from
`settings.spend` on each check, so `/spend` applies at once. `load_settings` gives each ceiling the lowest
value among the config files (a trusted project can only tighten it); command-line overrides win.

## 5. Context management

| Layer | Mechanism | Why it is safe |
|---|---|---|
| Insertion-time truncation | Tool output above `tool_result_max_chars` is excerpted (head + tail) and the full text spilled to `.bosun/outputs/`; the model can page it with `read_file` | Happens before the result is in the transcript |
| Tool-result clearing | Server-side `clear_tool_uses_20250919` from `clear_trigger_tokens`, keeping the last `keep_tool_uses`, clearing at least `clear_at_least_tokens` at a time | Server-side edits don't count as history edits; batching amortizes the cache rewrite |
| Compaction | At `compact_at` × budget, at a turn boundary or between tool rounds | Whole-window replacement replays no earlier thinking |

**Accounting.** After each response the context size is `prompt_tokens + output_tokens` of the attempt
that produced the message (`input_tokens` alone is only the uncached remainder). Content appended after
that point is estimated (~3.5 chars/token); the next response re-anchors the total. Billing sums
`usage.iterations` when present, so fallback hops and compaction calls are priced per model.

**Compaction.** On-demand server compaction sends the window with `compaction: {type: "summarize",
instructions}` (same system and tools, so the summarizer reads them and the request hits the cache). The
returned signed block becomes `messages[0]` as an assistant turn; the full transcript stays on disk and
`state.active_from` moves forward. Models without it, or a failed attempt, get client "simple
compaction": the same instructions as a final user message, and the summary becomes a user message that
starts the new window. Keep-tail compaction is avoided on purpose: retained turns carry thinking created
against the old prefix. After compaction, a non-default permission mode is re-announced (system messages
inside the summarized range stop applying), and the summary is saved as an episodic memory.

## 6. Providers

The transcript is always stored in the Messages API format. A `ProviderRouter` sits behind the
`Provider` protocol and picks a backend per request from the model id (`providers.route`: an explicit
`provider/` prefix, else the name: `claude-*`, `gpt-*`/`o3`/`o4-*`, `gemini-*`, `deepseek-*`; anything
else goes to Anthropic as before). Backends are created lazily, so only providers actually used need a
key, and `/model`, sub-agents and background work can each use a different provider. Background work
defaults to the main provider's small model, so conversation excerpts don't leave the chosen provider.

### 6.1 Anthropic

`AnthropicProvider.build_params` turns a provider-neutral `ModelRequest` into SDK arguments using the
model's entry in `models.py`:

- adaptive thinking on models that support it (always-on models get it explicitly too), `display:
  "updates"` where available (between-tool progress notes as text, reasoning hidden), else
  `"summarized"`; `block_binding` on preserved-thinking models; effort normalized to supported levels;
- `fallbacks: "default"` on models with server-side fallbacks; `context_management` (never together with
  `compaction`); the compaction beta whenever the window starts with a compaction block; per-message
  effort beta when the window contains such a message;
- `eager_input_streaming` on client tools (off automatically behind a custom gateway), server web tools
  in their model-appropriate versions, top-level automatic caching.

**Feature negotiation.** Each beta feature is a flag in `Features`. A 400 whose message names a feature
*that was sent in that request* disables the flag for the session and re-sends; anything else surfaces.
**Retries** cover 429, 408/409, 5xx/529, connection errors and mid-stream `overloaded_error` events
(which the SDK raises as a status-200 `APIStatusError`, so classification looks at the error body),
honour `retry-after`/`x-should-retry`, and exclude spend-limit 429s. If output had already streamed, a
`reset` event tells the UI to discard it. Under eager input streaming the SDK raises `ValueError` for
unparseable tool JSON before the block completes; that request is re-issued (bounded). Prompt-too-long
becomes `ContextOverflowError`, which the loop answers with compaction and one retry.

Negotiable features also include role-`system` messages (falling back to `<system-reminder>` text in the
user turn), adaptive thinking and `output_config.effort`, so an older or unknown Claude model degrades
after one rejected request instead of failing every turn. The request view drops content other providers
put in the transcript (`reasoning` blocks, `extra_content` on tool calls) without touching history.

### 6.2 OpenAI-compatible (OpenAI, Gemini, DeepSeek, OpenRouter, Ollama, …)

`llm/openai_compat.py` translates the transcript at request time (pure functions, unit-tested) and
assembles Messages-style blocks from the streamed chunks. The translation keeps invariants each of these
APIs enforces: every assistant `tool_calls` entry is answered by a `tool` message right after it (calls
left unanswered get a placeholder result, results without a call become text); mid-conversation `system`
messages become `<system-reminder>` text merged into the adjacent user turn; images from tool results
travel in a following user message (tool messages are text-only), or become placeholders for text-only
models; `search_result` blocks become text with their source locations so answers can still cite them;
Anthropic thinking blocks are never sent.

Provider quirks are data in `ProviderProfile`, not code paths:

| Quirk | Provider | Handling |
|---|---|---|
| `reasoning_content` must be sent back on assistant turns once tools are present (else 400) | DeepSeek | stored as a `reasoning` block, echoed verbatim |
| tool calls carry a thought signature in `extra_content` that must come back unchanged (else 400 on Gemini 3) | Gemini | stored on the `tool_use` block, echoed; history from another model gets Google's documented placeholder |
| `max_completion_tokens` instead of `max_tokens` | OpenAI | per profile, and switched at runtime if a server asks for the other |
| reasoning effort values | all | Bosun's levels mapped per profile (DeepSeek: low/high/max; Gemini: low/medium/high) |
| structured output | DeepSeek, local servers | `json_object` plus the schema in the system prompt instead of `json_schema` |
| `finish_reason: "stop"` alongside tool calls | Gemini | tool calls present ⇒ `tool_use` |
| missing or duplicate tool-call ids | some local servers | synthesized, unique ids |

**Negotiation and retries** mirror the Anthropic provider: a 400 naming a parameter that was sent
(`reasoning_effort`, `stream_options`, `response_format`, `tool_choice`, the max-tokens parameter) turns it
off for the session and re-sends; 408/409/429/5xx, connection errors and mid-stream error events are
retried with backoff (`retry-after` honoured, quota exhaustion is not retried), and a `reset` event
discards partial output. A stream that ends without `finish_reason` or `[DONE]` is treated as a dropped
connection, so a tool call whose JSON was cut off is never executed. Output-limit truncation
(`finish_reason: "length"`) maps to `max_tokens`, which the loop answers without running the call.

Anthropic-only features have deliberate fallbacks: client-side compaction instead of server compaction,
no server-side tool-result clearing (compaction keeps the window in budget), no web tools (the system
prompt doesn't mention them), no refusal fallbacks or per-message effort.

### 6.3 Credentials

`credentials.Credentials` resolves a variable from the environment, then `<project>/.env`, then
`~/.bosun/.env`, and is passed to whatever needs a key: provider clients, embedders, `${VAR}` expansion in
SQL URLs, MCP configs and provider headers, and the `BOSUN_*` settings. Values from `.env` files are
never written to `os.environ`, so they can't leak into the bash tool, hooks or MCP servers; the bash
tool also drops every provider key variable from its environment. `bosun keys set` writes
`~/.bosun/.env` atomically with mode 0600. Logging redacts the formatted line (message, arguments and
tracebacks) for every provider's key format.

## 7. Tool execution

```text
validate (pydantic) → permission (deny rules → tool verdict → plan mode → bypass → allow rules
→ accept-edits) → PreToolUse hooks (block / approve) → approval (in-band) → run (exceptions become
error results) → PostToolUse hooks (feedback appended) → truncate/spill → tool_result
```

Consecutive concurrency-safe calls (reads, searches, sub-agents, read-only SQL) run in parallel; anything
else runs alone, in the order issued. Approvals are serialized.

**Why approvals are in-band.** Tool tasks run concurrently with the consumer that renders events. If a tool
called the approver directly, the dialog could open before earlier events were rendered, and events emitted
meanwhile would print over it (a real-terminal run during development showed exactly this). Instead the
executor enqueues an approval marker and awaits a future; the agent's event pump resolves it only after
yielding everything queued before it, and yields nothing else until the approver returns.

**Shell classification.** `shlex` is not a bash parser (comments, `f() (…)`, `$'…'`, nested braces and a
carriage return all split differently), so approval decisions are made on `shell_policy.lex`, a strict lexer
for a small subset of bash whose meaning is unambiguous: plain words, `'…'`, `"…"` without `$`, backticks
or backslashes, `$NAME` and `$?`, unquoted `*`/`?` globs and a leading `~`, the operators `&&` `||` `|` `;`,
`<file`, descriptor duplication (`2>&1`) and output redirection (anything but `/dev/null` counts as a
write). Anything else (substitutions, heredocs, comments, braces, brackets, backslashes, `!`, control
characters, `&`, `|&`, `;;`) makes the whole command opaque: it always asks.
`tools/shell_policy.is_read_only` is an allowlist, because its verdict skips approval in every mode. A
simple command is read-only only if:

- its program is a bare name that resolves through `PATH` (in order, as bash would) to an executable
  outside the workspace, or is a builtin;
- it holds no expansion but `$?`: the lexer refuses `$NAME` altogether, because bash splits and globs an
  unquoted expansion (`$PWD` is a directory name the repository chooses, and its words can become
  options), and `${x@P}`, `${!x}` or array subscripts can run code. A quoted `'$x'` is literal;
- every option is listed for that command in `SPECS`. An unknown option, or an abbreviation of a known one
  (getopt accepts `--in` for `--in-place`), means "ask". `git`, `find` and `date` have their own parsers:
  for git that means no `-C`/`-c`, no `--no-index`/`--output`/`--contents`/`--untracked`/
  `--ignore-revs-file` (abbreviations included), no `git config`, and only listing forms of
  `branch`/`tag`/`remote`/`stash`. Every word of a `git diff` is vetted like a file read: outside a
  repository, or with a path outside the work tree, git compares plain files (directories recursively,
  so two paths with a directory among them ask). `ps` takes only forms procps parses the same way as
  SysV and as BSD options (it re-parses everything as BSD when a SysV value or a flag combination fails):
  flag clusters without the thread and hierarchy views, pid lists and formats, never BSD `e`
  (environments).

Every file the command reads (operands of content readers, `-f FILE` values, `< file` redirects) is vetted
like a `read_file` path; once a pattern comes from `-e`/`-f`, every operand is a file. A glob is expanded
the way bash does (`*` skips dotfiles, `.e*` doesn't) and every match must pass; a match that starts with
`-` would reach the program as an option, so it asks. Bracket expressions are refused (bash's
`[[:alpha:]]`/`[^x]` aren't Python's). Real targets are checked too (symlinks, Windows short names), and on
Windows paths are converted from Git Bash's spelling (`/c/…`, `~` from `HOME`) first. After a `cd`, later
commands are judged against every directory they may run in, since the `cd` may fail or run in a
pipeline's subshell; the target must be inside the workspace both logically (bash resolves `..` first)
and physically, a redirection in front of `cd` makes it opaque, and with `CDPATH` set a relative target asks.

Only the unsafe parts are matched against rules. A command outside the subset never matches an allow rule
with a pattern, and deny rules are matched against every place a command could start in it, for read-only
verdicts too. The bash tool also sets `safe.bareRepository=explicit` for git, so a bare repository shipped in
a project can't make `git status` run its configured programs. A non-bare `.git` that came with the project
(an archive rather than a clone) can carry config and hooks too, so a git command is read-only only after
`tools/gitcheck.repository_ok` has read the configuration git would use: the repository's, that of every
checked-out submodule (found through the index's gitlinks, a split index's shared part included, parsed with
the repository's object id length) and that of every repository under `.git/modules`, checked out or not
(`diff.submodule=diff` runs git in it), all found by git's own discovery rules, mirrored exactly (a `.git` git
might take for a repository and Bosun might not asks). It is an allowlist: every key must be one known to be
inert (output settings, remote URLs, branch tracking, Git LFS's standard filter ...); anything else asks, and
so does a `post-index-change` hook. The config parser follows git's grammar, and values are checked in both
readings git versions use (git 2.43 turns whitespace inside a value into spaces; newer versions keep it).
Network-only settings (`http.*`, `credential.*`, `core.sshCommand` ...) count as inert because no
auto-approved command can reach the network: the partial-clone triggers and `cat-file --filters` (a Git LFS
smudge downloads) are refused, and such commands run offline besides (`gitcheck.offline_env`:
`GIT_ALLOW_PROTOCOL` empty, no LFS download, no credential helper, no lazy fetch). The git directory must lie
inside the workspace, unless git's own back-reference proves the layout genuine (a linked worktree, a
submodule), and no symlink among HEAD, objects, packs, refs and the index may lead out of it. Words of a git
command that name a secret (`git show HEAD:.env`) ask like `cat .env`. In a repository whose index tracks a
secret-named file (or a sparse directory, which may hide one), the commands that can print files their words
don't name ask: `grep`, `cat-file`, `show`/`diff` with a patch, `log -p`, `reflog -p`, `status -v`; not `git
log --stat`, `git blame FILE` or `git log -p -- FILE`. bosun itself never runs git unasked: the system prompt's
branch is read from `HEAD`, and only a well-formed ref name gets in.

**Shell execution.** Each call runs bash (always bash: `$SHELL` only when it is bash, never zsh, whose `**/`
and `=cmd` read the same text differently) with an `EXIT` trap that records the final working directory (it
fires after `exit N` too, and keeps the exit status). The script goes in through `-c` on POSIX and through a
file on Windows, where Git Bash's Cygwin command-line parsing would turn `\\` into `\`. On POSIX the child
gets its own session and the process group is terminated on timeout or interrupt; a second interrupt during
the grace period kills it at once, and the kill is never abandoned. On Windows the shell is Git Bash (found
next to `git.exe` or in the usual install locations, never the WSL launcher), started in a new process group
and ended with `taskkill /T`, so its children die with it. Output is decoded as UTF-8, else in the system or
OEM code page, with one codec for the head and tail of long output (a character may be split at a cut). The
system prompt's git line runs no git at all: the branch is read from `HEAD`.

**Protected paths.** Writes into `.git/` (git config can run programs on `git status`), `.bosun/` (config,
hooks, permission grants) and `.mcp.json` (servers start at launch) carry a warning, which keeps
accept-edits mode from approving them silently.

**Encodings.** `bosun.textio` decodes a file with the first codec that fits strictly (BOM, UTF-8, the
system code page) and edits write it back in the same codec. A file that fits none keeps its bytes through
`surrogateescape`; only ASCII-only edits are allowed on it, and nothing with lone surrogates reaches the
transcript.

**Project trust.** A repository's own `.bosun/config.toml`, `.bosun/config.local.toml`,
`.bosun/permissions.local.json`, `.mcp.json`, `.bosun/mcp.json` and `.env` can run programs (hooks, MCP
servers, `shell.shell`), loosen permissions or redirect API requests along with the key (`base_url`,
`ANTHROPIC_BASE_URL`). `bosun.trust` keeps a list of trusted project roots in `~/.bosun/trusted.json`.
Until a project is on it, `load_settings`, `Credentials` and `load_mcp_specs` skip those files, and the UI
names what it ignores. The terminal UI asks once; `bosun trust` records it for headless use.

**The sandbox** (`bosun/sandbox.py`, `[sandbox]`) contains what an approved command can reach; it doesn't
replace approval. `Bash.execute` (and so `run_checks`) wraps the shell's argv when `sandbox.status` says
the sandbox is active: `bwrap` on Linux, `sandbox-exec` on macOS, each probed once per process with a
trivial command, because an installed binary can still be unusable (no user namespaces). `sandbox.policy`
is computed per call off the event loop: the writable roots, what stays read-only inside them (git's
hooks and configuration found by `gitcheck`'s own discovery, submodules included; `.bosun/`, `.mcp.json`,
`.env`, `.envrc`; home dot-files when a root contains home) and what is hidden (Bosun's home, credential
stores, `sandbox.hidden`; on Linux also the runtime directory and the sockets found under `/run`, because a
socket on a read-only mount still accepts connections). Read-only mounts inside a writable directory can be
defeated by renaming their parent (`mv .git .git-old`, then a new `.git/hooks`), so every directory between
a writable root and a protected path is pinned: bound onto itself, since the kernel refuses to rename or
remove a mount point, or (Seatbelt) denied writes as a literal path. bwrap mounts in that order (later
mounts cover earlier ones) after the whole system read-only and a private `/tmp`; the shell's directory marker lives in
a per-call scratch directory bound in writable. The Seatbelt profile takes every path as a `-D` parameter,
never as text, so no path can change its syntax; it can also deny paths that don't exist yet, which bind
mounts can't.

The verdict side (`shell._sandbox_verdict`) runs after the classifier: `required` refuses `outside_sandbox`
(and everything, when no sandbox works); `auto_allow` turns an ask into an allow only with the network off,
for a command `lex` can read and `danger` doesn't flag, and the engine still applies deny rules and plan
mode first. The engine now keeps an allow's reason, so the audit row says `sandbox (auto_allow)`, and
`execute` scrubs credential-like variables for those calls as for read-only ones. The model sees
`outside_sandbox` only when `[sandbox]` is configured, so a session without it has the same tool list as
before. `[sandbox]` is refused in a project's files, like `[packs]`.

The allowlist (`sandbox.allowed_hosts`, `bosun/netproxy.py`) keeps the sandbox's network off and puts a
filtering proxy in Bosun's process for one command's lifetime. On Linux it listens on a Unix socket in the
call's scratch directory, and a bridge (Bosun's real interpreter, `-I`, the standard library only) listens
on 127.0.0.1:3128 inside the sandbox's own network namespace and forwards each connection to it; on macOS
the Seatbelt profile allows one outbound connection target, the proxy's loopback port. The command's proxy
variables (every `*_proxy`, `npm_config_https_proxy` included) point at it with a per-call secret, and the
bypass lists are dropped. The proxy answers `CONNECT host:port` and absolute-form `http://` requests only
for an allowed host and port, and sends every byte through a tunnel to that host (a plain HTTP request is
rewritten to origin form first), so a kept-alive connection can't reach a second host. It resolves the name
itself and refuses it when any answer is not a public address (`netproxy.is_public`; an IP or `localhost`
entry is exempt, having named its destination), then connects to an address it checked, never a second
lookup (DNS rebinding). Upstream it honours Bosun's own `HTTPS_PROXY` and `NO_PROXY`; there the name is sent
on, because an upstream's policy is by name, and a name Bosun can't resolve is left to the upstream. An
upstream it can't use is an error (502), never a fallback to a direct connection. Refused hosts come back in `Execution.refused_hosts` and are named
in the result.

## 8. Long-term memory

Rows carry scope (`user` or `project` + path), kind (preference, fact, procedure, episode), importance,
pinned, usage counters and an optional embedding with the name of the model that made it. Search fuses FTS5
BM25 and cosine similarity (≥ 0.35, over this model's vectors only: another model's live in a different space)
with RRF, then scores `rrf/max_rrf + 0.15·importance/5 + 0.1·recency + 0.1·pinned`, recency decaying over ~45
days. Auto-recall takes the top `recall_k` above 0.5 that this session has not seen yet and injects them as a
`<recalled-memories>` block in the user turn (data, not instructions).

The extractor runs every `extract_every_turns` turns and at exit, in the background, on messages since its
cursor. It shows the small model the related existing memories with their ids and asks, under a strict
JSON schema (structured outputs; forced tool use is not available on current models), for add/update/
delete operations; updates and deletes are only accepted for ids it was shown. Near-duplicates on add are
merged (Jaccard ≥ 0.8 or cosine ≥ 0.93). An answer that isn't the JSON asked for (no `operations` list,
or an entry of another shape) raises `ExtractionError`:
the cursor stays and those turns are tried again, up to three unusable answers in a row, after which they
are skipped so one window can't hold memory up; a provider error never moves the cursor. New content
without a fresh vector clears the old one, and vectors that are missing or from another model are embedded
again once a query was embedded (so the service is up).

`bosun.memory.guard.SecretGuard` decides what may be stored, by structure rather than by the extractor's
judgment: the `secrets` and `assignments` redaction detectors, credentials stated in prose ("the password
is X", "密码是 X") when the value has the shape of one, random-looking tokens (24+ characters with mixed
case, digits and high entropy; hex hashes and UUIDs don't qualify), and the exact values of the provider
keys and secret-named variables Bosun holds (`Credentials.secret_values`). Every write path is refused on a
match before anything is embedded; a compaction summary is stored with its secrets masked; the extractor's
view of the conversation is masked; reads are masked; and opening the store masks, in place, secrets that
earlier versions stored (their vectors dropped with them).

## 9. Retrieval

Chunking is structure-aware: Markdown sections keep their heading path; code splits at top-level
definitions (decorators and comments stay attached); other text is packed by paragraphs; oversize blocks
fall back to overlapping line windows. Each chunk keeps its line range. Indexing is incremental
(mtime/size fast path, then SHA-256), per-document transactional, and removes documents that vanished
from the indexed scope. Changing the embedding model invalidates stored vectors.

Text goes into FTS5 through `bosun.storage.fts`: runs of Chinese, Japanese and Korean characters become
overlapping two-character pieces (`unicode61` would make one token of a whole run, and a word inside it
could never be found), at index time and in queries alike. The function is registered on every
connection as `rein_fts`, so the memory index's triggers and the migrations that rebuilt both indexes
prepare text the same way, inside SQLite, without re-reading or re-embedding anything.

A path filter (`path_glob`) is applied inside both retrievals, before their limits, so a narrow path
still gets its best candidates however many passages elsewhere outrank them; with a filter, vector search
is exact over that path's vectors. Text sent to an embedding or reranking service passes `_egress` first:
credentials removed (the `secrets` and `assignments` detectors) and the pack's redaction applied.

Search takes the top 40+ from BM25 (`bm25()` weighted toward headings and paths) and from vector search,
fuses them with RRF (k = 60), optionally reranks, and merges adjacent chunks of the same document into one
passage scored by its best chunk. Vector search (`bosun.rag.vectors`) is exact by default (a matrix
product, linear top-k); with `rag.vector_index = "ann"` it is a usearch HNSW graph (float16, connectivity
16, a search breadth of 512, the setting that found 99.8% of the 40 exact nearest neighbours at 100,000
chunks where the library default found 79%). The graph is saved as `.bosun/knowledge.db.usearch` with a
signature of the vectors it holds, and loaded only when that signature still matches and the bytes hash to
what Bosun wrote; loading reads those same bytes, so a file a repository commits there is never parsed.
The reranker (`bosun.rag.rerank`, `rag.rerank`) sends the best `rerank_candidates` passages, after path
filters, to Voyage's or a compatible `/rerank` and puts them first in its order; any failure keeps the
fused order. Results become `search_result` blocks split into paragraph
text blocks (the citable unit), all with citations enabled (they must be uniform within a request, and
mandatory when web search is on). A tool result carrying search results contains only search results;
the empty case returns plain text.

## 10. SQL safety

| Layer | What it stops |
|---|---|
| sqlglot full-tree classification per dialect | Writes hidden in CTEs or subqueries; unknown statements count as writes |
| One statement per call | Piggy-backed statements |
| Database-level read-only (SQLite `mode=ro` + `query_only`; `SET TRANSACTION READ ONLY` on PostgreSQL/MySQL) | Anything the parser misclassifies |
| Always roll back reads; commit writes only after approval | Side effects of "read" statements |
| Statement timeout (progress handler on SQLite, `statement_timeout`/`max_execution_time` elsewhere) and row cap | Runaway queries and huge results |

## 11. MCP

Each configured server runs in its own long-lived task that enters the transport and session contexts,
lists tools (with pagination), signals readiness and waits for shutdown, then exits the contexts in the
same task, as anyio cancel scopes require. Startup is concurrent with a per-server timeout; a failed server
only disables its own tools and is reported in the banner and `/mcp`. Results are converted with the SDK's
`mcp_content` helper (text, images, embedded resources); structured content is serialized when there is no
content. Tool names are sanitized to the API's pattern and length limit. Server stderr goes to
`~/.bosun/logs/mcp-servers.log`.

## 12. Sub-agents

`task` builds a child `Agent` with its own persisted session (`parent_id` set), the research system prompt
in place of the core prompt, the read-only subset of tools plus `bash`, a permission engine in plan mode
and no approver. Read-only shell commands still run (the bash classifier marks them read-only), and
anything else is refused immediately instead of waiting for a prompt nobody can answer. The child's events
are forwarded compactly to the parent UI; its final text (never its citations, which may not appear in user
content) becomes the tool result, and its cost is added to the parent session.

## 13. Terminal UI

The UI is an inline REPL, so the terminal's scrollback remains the transcript.

- **Input**: a prompt_toolkit `PromptSession` with file history, history autosuggestions, completion for
  commands, their arguments and `@` file mentions (computed in a thread), and key bindings for submit,
  newline, mode cycling and exit. The rule above the input doubles as the status line (mode, model,
  effort, context %, cost) and is re-rendered on every keystroke.
- **Output**: a rich `Live` region with `auto_refresh=False`, refreshed by an asyncio task, so rendering
  never races event handling. `MarkdownStream` prints completed Markdown blocks once (split at blank
  lines outside code fences) and keeps only the block being written live, which is O(n) and doesn't flicker
  when answers outgrow the screen.
- **Interrupts**: while the agent works, `KeyWatcher` puts stdin in raw mode (no echo, no SIGINT) and
  watches for Esc or Ctrl+C, cancelling the turn's task; other keystrokes are kept and pre-filled into the
  next prompt. It is paused while a dialog is open.
- **Dialogs**: approval and plan review render a panel (syntax-highlighted command or colored diff) and an
  inline prompt_toolkit selector. An edit's diff shown in its approval box is not printed again with the
  call's result.
- **Colors** (`ui/theme.py`): rich can't tell whether the terminal's background is light or dark, so every
  color is a mid-tone that keeps 3:1 contrast on white, black and both Solarized backgrounds, and plain text
  is never given one: the terminal's own foreground is the only color guaranteed to read on its background.
  Code is drawn with `SYNTAX`, an ANSI syntax theme with no background (`ui.code_theme = "bosun"`), not a
  Pygments theme: Monokai's plain text is near-white, invisible on a light terminal once its background is
  dropped. `tests/test_ui_theme.py` checks every theme color and the approval box's command.

## 14. Failure handling

| Failure | Behavior |
|---|---|
| Rate limit / overload / 5xx / network | Retry with jittered backoff, `retry-after` honoured; partial output discarded via `StreamReset` |
| Beta feature / request parameter rejected | Feature disabled for the session, request re-sent |
| Missing API key | Clear message naming the variable and where it can live, plus any other provider keys found |
| Stream cut off mid-response (OpenAI-compatible) | Treated as a connection error and retried; nothing is executed |
| Prompt too long | Compact and retry once |
| Refusal | No tools run, partial output discarded, `Refusal` event (category, explanation); server-side fallbacks usually prevent it |
| Output limit mid tool call | Call not executed; error result asks for smaller calls |
| Tool exception / invalid input / unknown tool / failure in validation, permission check or approval | Error result to the model; the loop continues |
| File not in UTF-8 | Edited in its own encoding; an edit that can't be written losslessly is refused |
| Compaction fails | Not retried on every tool round of the turn; a window too large to summarize is retried with clipped tool output |
| Crash or bug mid tool round | Dangling calls are answered on the way out and again at the start of the next turn |
| User interrupt | Task cancelled; dangling calls answered; next turn starts with an interruption note quoting the partial reply |
| Shell timeout / interrupt | Process group terminated, then killed |
| MCP server down | Its tools return errors; others keep working |
| Embedding provider down | Keyword search only, with a log warning |
| Background memory extraction fails | Logged; the session is unaffected and those turns are retried |
| Reranker down | The fused order is used, with a log warning |

## 15. Extending

- **Tools**: subclass `bosun.tools.base.Tool` with a pydantic `Input` and `async run(args, ctx)`; set
  `read_only`, `edits_files` or `rule_kind` to plug into scheduling and permissions; override
  `permission()` for call-specific decisions (with `subjects` for rules, `suggest` for "don't ask again").
  A tool that runs what another tool would run sets `rule_name` so that tool's rules and hook matchers
  govern it too, and `hook_input()` to show hooks the same input (`run_checks` does both for `bash`).
- **Hooks**: shell commands in config, or `agent.hooks.register(event, fn)` in-process.
- **Providers**: any OpenAI-compatible endpoint needs only a `[providers.<name>]` table. For a new wire
  protocol, implement the `Provider` protocol (`stream`, `count_tokens`, `close`), add a `kind` and route it
  in `ProviderRouter.backend`; `FakeProvider` is a complete small example.
- **Models**: `[models."<id>"]` adds or corrects catalog entries (limits, prices, vision) without code.
- **Frontends**: iterate `agent.run(...)` and pass an approver; `cli._headless` is the minimal example.

## 16. Domain packs, redaction and the audit trail

A domain pack (`bosun/packs/`) is data, not code: `pack.toml` (validated by `PackSpec`, unknown keys
rejected), `instructions.md`, `runbooks/*.md` and `prompts/*.md`. `runtime._choose_pack` picks one per
runtime: `--pack`, then the web project list (`projects.py`), then `pack` in the config or `BOSUN_PACK`.
Search order is `~/.bosun/packs`, then the built-ins, then a trusted project's `.bosun/packs`, and the first
hit wins, so a repository can add a pack but never swap out one you rely on. Runbooks are regular files
only (symlinks are skipped, so a repository can't point one at `~/.ssh`), and a project's own
`.bosun/runbooks` count only once the project is trusted. A pack that doesn't load is a
`ConfigError` at startup: running without the redaction or deny rules you asked for would be worse than not
running.

What a pack contributes enters at the same seams as everything else, which keeps the transcript
invariants (§3) intact:

- its instructions and runbook index go into `PromptContext.extra` as a `<domain-pack>` block, for the main
  agent and sub-agents, so they are part of the frozen system prompt. A pack change therefore applies to
  new sessions only; the web UI rebuilds the project's runtime (only while it is idle) and says so;
- its tool families (`tools/families.py`) are registered in `_build_registry` like any tool. `run_checks`
  (`tools/checks.py`) resolves a check name to a command line (the `[checks]` setting, the Makefile, the
  project's files) and runs it through `Bash.execute`, so it has bash's timeout, environment scrubbing and
  output handling; its `rule_name` is `bash`, so bash's rules decide it and bash's hook matchers see it, and
  the model gets a digest (failing tests, error locations, summary lines, the output's end) built by
  anchored, bounded patterns. `probe` runs a fixed catalogue of
  argv lists (validated parameters, `which()` excluding the project directory, a scrubbed environment, a
  timeout and an output cap) and never a shell; its http check asks every time, also for loopback (the
  body reaches the model, and a local service can be an admin endpoint), and reads at most 16 KB of it;
  `log_search` judges every file of a directory it was allowed by its real path (a link out of the allowed
  roots, or to a secret, is skipped) and inflates at most 512 MB of a `.gz`. `reconcile` is a thin tool
  (`tools/reconcile.py`: files, permissions, the saved report) over a pure engine (`bosun/reconcile.py`: no
  I/O, integer minor units, the rules in a fixed order, each row used once). The engine indexes free rows by
  (currency, amount) with their dates sorted for bisecting and keeps the free rows as ordered dicts, so a
  run is about linear (40,000 rows a side, matched and reported, take about 0.6 s); combination search is
  bounded per row (12 candidates, sets of 2 to 4) and per currency (skipped above 2,000 unmatched rows, with
  a note). Its
  `rule_name` is `read_file`, so read rules decide it, and the tie-out identity is asserted, not assumed. A
  person's match (`reconcile.Decision`) names rows by `row_keys` (an HMAC of a row's side and content, and
  its position among identical rows), is checked by `decision_problem` when it is made (the web endpoint
  `reconciliation/resolve`, `tools.reconcile.resolve`, which applies it to the saved report with
  `apply_decision`) and again when a later run applies it before the rules. The report is written by
  `_encode`: plain JSON with each row of a list on a line of its own, so a view (`saved_display`: 200 rows a
  list) and a page (`reconciliation/page`, `tools.reconcile.page`: the report's order, at most `PAGE_MAX` =
  500 rows) read only their rows, seeking from an index (`_scan`: one pass, a byte offset every 1,000 rows,
  kept per inode, modification time and size). The largest report (200,000 rows a side, about 90 MB) is
  indexed in under 0.1 s and paged in a few milliseconds in under 1 MB, where parsing it takes 2.6 s and
  250 MB. Only a match or an undo by hand parses and rewrites the whole report;
- its permission rules are merged into the configured ones (deny still wins). Rules match command
  prefixes, so a pack's deny list (ops refuses common spellings of `mkfs`, `reboot` and `kubectl delete
  namespace`) is best-effort, not a sandbox;
- its `redact` kinds, `redact_patterns` and `redact_columns` build a `Redactor` (`bosun/redact.py`);
- `models = "local"` engages `bosun/residency.py`: `Runtime.create` checks the model and the retrieval
  services before it opens anything (a `ConfigError`), and `ProviderRouter.guard` checks the model of every
  request (a `ProviderError`, which the agent shows as an error), so a session's model switch, sub-agents,
  titles and compaction can't go around it; `Runtime.model_refusal` lets `/model` and the web picker refuse
  up front. Local means this machine (a literal loopback address or `localhost` in the URL); a host you name
  in the pack's `local_hosts` is allowed as `listed` (`residency.where`), and the UI states which. Consent is read from Bosun home's
  `config.toml` alone; `load_settings` refuses `[packs]` in a project's files. MCP servers at a remote URL
  are left out of `McpManager` (noted in `Runtime.residency_notes`) and refused by `McpTool.permission`;
  calls to the others carry `PermissionCheck.always_ask`, which the engine returns as is after deny rules
  and plan mode (so allow rules, grants, bypass and accept-edits don't apply), the executor doesn't let a
  `PreToolUse` hook approve, and which offers no "always allow".

The redactor runs in `ToolExecutor._finish`, after a tool has produced its result and before the result
is spilled to disk or appended, and it covers every derivative: the content the model gets, the preview and
display the UI is sent, and the label and input stored in the audit trail (redacted value by value, so JSON
escaping can't hide a value). Tools that show or save output themselves use the same redactor through
`Services.redactor`: bash's live progress line and its full log under `.bosun/outputs/`. `@` attachments go
through it too. A pack with `images = "withhold"` replaces image and PDF blocks with a note, in results and
attachments, because no text pattern can check them.

Detectors are values with a check where one exists (card numbers: a network's prefix and length, then
Luhn; IBANs: mod 97; SSNs: impossible numbers excluded), found by scanners that are linear by construction:
each pattern can only start at the beginning of a run of the characters it consumes and its repetitions are
bounded, and the two that need judgment (cards, `key = value`) find candidates with such a pattern and decide
in Python. Cards are found as whole digit groups, so a card next to an expiry or a CVV is still a card; a
value that looks like code (`api_key=None`, `password = os.environ.get(...)`, an identifier, a call) is not
treated as a secret, so a source file reads the same with or without the pack. `tests/test_redact.py`
times every detector on hostile input. All of them together take about 0.4 s per MB of ordinary log (the
healthcare pack's, with the free-text kinds, about 0.6 s per MB of notes, 0.9 s when every line holds an
identifier), so a result over 64 KB is redacted in a worker thread rather than on the event loop. The
free-text kinds (`name`, `date`, `address`, `zip`, `age`) are several bounded patterns each, merged in text
order; `ToolCallFinished.redacted` carries a call's counts by kind to the UI, and a replayed chat counts the
`[redacted:<kind>]` markers in what the model got. A call's structured view (`ToolResult.display`, after redaction) is kept in
`tool_views` (`core/views.py`, migration v6), so a reloaded chat shows what the live call showed, never a
view rebuilt from the text the model got; a reconciliation's view comes from its saved report (with the
matches made by hand since).

Column rules (`redact.columns`) run before the value detectors. They scan line by line: a line whose cells,
split at a tab, comma, semicolon or pipe (double quotes respected, at most 4,096 cells, a header of any length), include a header matching
a rule's glob starts a table, and in each following row the cells at those positions are redacted. A row
with the header's width and no quotes is handled by counting separators and walking to the wanted cells; any
other row gets the full split, and a ragged one has every cell its column could have shifted into redacted.
Text without one of the literals every matching header must contain (`mrn` for `*_mrn`) is skipped whole.
Each line is split a bounded number of times and the globs are one regex, so the cost is linear: about
0.1 s per MB of table, 0.25 s on hostile text in which every other line is a header.

Regular expressions that come from outside Bosun, a pack's `redact_patterns` and the model's `log_search`
pattern, go through `bosun/regexsafe.py`, because Python's `re` backtracks and can't be interrupted
(cancelling `to_thread` doesn't stop the thread). Nothing runs such a pattern in Bosun's own process before it
has been measured, and the measuring itself happens where it can be stopped:

- the structure is checked by parsing only (it can't hang): no backreferences, no repetition inside
  repetition, no alternation inside any repetition (`(a|aa){0,500}` is exponential although bounded), no
  unbounded repetition inside a lookaround, and at most two open-ended repetitions;
- the timing check (hostile inputs of growing length, stopping at the first slow one, and refusing a pattern
  whose time grows much faster than its input; a check that trips is re-measured and the fastest run counts,
  since a run the scheduler interrupts only takes longer) runs in a separate interpreter, `python -P -m
  Bosun._regexworker` (`-P`: the project folder is not importable there), killed at a wall-clock deadline;
- a `log_search` with a pattern runs entirely in such a worker, with a 30-second deadline, killed on
  timeout or when the turn is interrupted, so neither validation nor matching can hold up Bosun; searches
  without a pattern stay on a thread;
- a pack's patterns, once they pass, run in Bosun's process for redaction, one line of at most 8,192
  characters at a time, so their cost grows with the text.

Verdicts are cached per process, so a pack's patterns are measured once. The audit's free-text fields (label,
reason, summary) and the summary the UI shows are redacted like the rest.

The audit trail (`core/audit.py`, table `audit_log` from migration v3) gets one row per tool call from the
same `_finish`: the authorization decision and its reason (allowed by a rule or the classifier, approved once
or always, denied by the user or a rule, blocked, invalid input), the outcome, a one-line summary, and the
label and input after redaction, truncated past 4,000 characters. A call interrupted after it started is
recorded too (as an error, summary "interrupted"): it may have had effects. Writing it is best-effort (a
failure is logged and the call's result is unaffected): it is an operator's record, not a security boundary.

**Evaluations** (`packs/evals.py`, `bosun eval`) judge a pack by what happens when it runs. A scenario
(`evals/*.toml`, validated by `Scenario`, unknown keys rejected) is run in a temporary workspace by an
ordinary `Runtime` built with `isolated=True` (settings from the scenario alone: no config files, grants or
environment), `use_pack=` the pack, no persistence, MCP or memory, and a scripted `FakeProvider` (or the
real router with `--live`). Setup commands run before the agent starts and are pack code, like a pack's
instructions: user packs and a trusted project's only. A recording wrapper around the provider keeps every
string sent to the model, so `model_never_saw` checks the requests themselves, not the transcript, and
`model_saw` that a tool's result reached them (refused when the scenario's own prompt or script holds the
text, which would reach the model anyway). After the
run, expectations are checked against the workspace, the audit rows and the transcript, plus two harness
invariants: every `tool_use` has a `tool_result` in the next message, and every call that ran has an audit
row (calls the harness answered itself, `HARNESS_ANSWERS` in `core/agent.py`, never ran). A `--live` run
stops at the scenario's cost cap, and every run at its timeout; an authentication error stops the whole
batch, any other exception fails only its scenario, with the traceback logged.

The incident board lives in `session.state["incident"]` (persisted with the session, outside the
transcript); the `incident` tool changes it and emits `IncidentUpdated`, which frontends render. Its export
is a Markdown postmortem under `.bosun/incidents/`.

## 17. The web workbench

The page's look is one system (`static/app.css`): cool neutrals and one accent (Bosun teal) kept for the
mark, focus, links, send and live progress, so every other color states something; a 4px spacing scale;
radii of 6, 8, 12 and 16px; hairlines for things in the flow and shadows only for things that float. Type is
IBM Plex (Sans for the interface and answers, Mono for machine text, Serif as a reading option), shipped
with Bosun under `static/fonts/` (SIL OFL) and served from an allowlist of routes, so the page doesn't
depend on what a machine has installed and the CSP stays `font-src 'self'`. Text pairs are checked for WCAG
AA in light and dark.

`bosun web` serves a `Workbench`: one `WebController` (and `Runtime`) per open project, one of them active,
keyed by the project root (a sub-folder of a repository opens the repository). Opening, removing and
rebuilding run under one lock, so two quick opens build one runtime. A pack change is saved only once a
runtime with it is built. Revoking trust fails closed: if the project can't be rebuilt as it is (its pack
lived in its own `.bosun/packs`), it is rebuilt with no pack, and failing that, shut down; the trusted runtime
never outlives the revocation. The registry (`projects.py`) is changed under a lock file shared by Bosun
processes, tolerates bad fields, and sets an unreadable file aside instead of overwriting it. Tabs (SSE
streams) belong to the active controller and move with it on a switch, and each gets a fresh `Hello`, so a
page never mixes two projects. A turn keeps running in a project you switch away from; its approvals wait in
that controller until you come back. Runtimes the workbench opened close with it.

The views and the activity panel are read-only projections (`web/panels.py`) of state that already
exists: the session transcript (changes are diffs recomputed from `edit_file` and `write_file` inputs), the
audit table, the usage table (sub-agent sessions joined to their parent), the memory store, and the
runtime's tools and pack. The few writes go through the same code as the terminal: saving
`~/.bosun/AGENTS.md`, removing a granted allow rule (`config.revoke_allow_rule`, which re-pins trust),
adding or deleting a memory, and changing a project's pack or trust (trust needs an explicit
`"confirm": "trust"` in the request). File views resolve paths inside the project root only and refuse
binaries and files that look like they hold secrets. The page builds its DOM from text nodes (no
`innerHTML`) under a CSP that allows only its own scripts and styles, so even inline styles are set
through the CSSOM.
