# rein

**A compact agent harness for Claude, OpenAI, Gemini and DeepSeek** — a terminal agent in the spirit of
Claude Code and Codex, kept small enough to read end to end (about 15k lines of Python in 63 modules, plus 6k lines of
tests), with the pieces a real agent needs:
streaming TUI and a browser UI, tools, MCP, RAG with citations, SQL, long-term memory, context management,
permissions, hooks, sub-agents, sessions and cost tracking. **Domain packs** turn the general agent into a
specialist for one kind of work: the flagship, `--pack ops`, is an on-call troubleshooter with read-only
probes, log clustering, an incident board and postmortems, with every tool call in an audit trail and
secrets redacted before the model sees them.

```text
 > fix the add function
⏺ I'll look at the calculator module first.
⏺ read_file(src/calc.py)
⏺ grep(def )
  ⎿  read_file(src/calc.py) · Read 2 lines
  ⎿  Found 1 line
⏺ edit_file(src/calc.py)
╭─ Edit src/calc.py ───────────────────────────────────────────────╮
│       -    return a - b                                          │
│       +    return a + b                                          │
╰──────────────────────────────────────────────────────────────────╯
 ❯ 1. Yes
   2. Yes, and don't ask again for edits for the rest of this session
   3. No, and tell Rein what to do differently
...
⏺ bash(python -c 'import calc; print(calc.add(2, 3))')
  ⎿  1 line of output · 0.0s
     5
⏺ Fixed add() in src/calc.py:2 — it subtracted instead of adding.
── ⏵⏵ accept edits (shift+tab to cycle) ──────────── opus-5-5 · medium · ctx 2% · $0.04 ──
>
```

rein speaks two wire protocols: the **Anthropic Messages API** (through the official SDK's streaming helper,
with every Claude-specific feature) and **OpenAI-style Chat Completions**, which covers OpenAI, Google
Gemini, DeepSeek, OpenRouter, Ollama, vLLM and LM Studio. The model name picks the provider, so a cheap
model is one setting away. Everything else is established libraries (MCP SDK, SQLAlchemy + sqlglot,
SQLite FTS5, pydantic, rich, prompt_toolkit); rein owns only what defines agent behavior: the loop, context
policy, permissions and memory policy.

---

## Contents

- [Quick start](#quick-start)
- [Using rein](#using-rein)
- [Domain packs](#domain-packs)
- [What's inside](#whats-inside)
- [Configuration](#configuration)
- [Design decisions](#design-decisions)
- [Development](#development)
- [Limitations](#limitations)

## Quick start

**Requirements:** Python 3.11+ and an API key for at least one provider (Anthropic, OpenAI, Gemini,
DeepSeek or OpenRouter), or a local Ollama server. Optional: `ripgrep` for faster search, a Voyage API key
for semantic retrieval.

```bash
pip install -e .                 # or: pipx install . / uv tool install .
```

Store your key once instead of exporting it in every shell. `rein keys set` prompts without echoing and
writes `~/.rein/.env` with mode 600 (or put `DEEPSEEK_API_KEY=...` in the project's `.env` yourself; see
[`.env.example`](.env.example)):

```bash
rein keys set deepseek           # or: anthropic, openai, gemini, openrouter
```

```bash
rein -m deepseek-flash           # interactive session; or set REIN_MODEL=deepseek-flash in .env
```

`rein keys` shows which keys were found and where (masked). Without `-m`, rein uses `model.name` from the
configuration (default `claude-opus-5-5`).

Optional extras: `pip install -e ".[pdf]"` (PDF reading/indexing), `".[voyage]"`, `".[local-embeddings]"`
(fastembed, offline embeddings), `".[dev]"` (tests and lint).

### Try the bundled demo

`examples/` is a ready-made project with a SQLite shop database, a small documentation corpus and a demo
MCP server, all pre-configured in `examples/.rein/config.toml` and `examples/.mcp.json`:

```bash
cd examples && rein
```

rein first asks whether to trust the project, because its `.rein/config.toml` and `.mcp.json` configure
a SQL connection and start an MCP server (see [Project trust](#project-trust)). Then ask, for example:

- *Which product category had the most revenue from shipped orders in 2026?* (SQL: `sql_schema` → `sql_query`)
- *How does Ledgerly retry tax-provider calls, and what should on-call do when the dead-letter queue grows? Cite the docs.* (RAG with native citations)
- *Count the words in this sentence with the demo MCP tool.* (MCP)
- `/review` — a custom slash command defined in `examples/.rein/commands/review.md`

## Models and providers

| Provider | Model names (examples) | Key variable | Notes |
|---|---|---|---|
| Anthropic | `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5` | `ANTHROPIC_API_KEY` | Every feature below |
| OpenAI | `gpt-5.4`, `gpt-5.4-mini`, `gpt-5.4-nano` | `OPENAI_API_KEY` | Chat Completions API |
| Google Gemini | `gemini-3.8-flash`, `gemini-3.5-flash-lite`, `gemini-2.5-flash-lite` | `GEMINI_API_KEY` | OpenAI-compatible endpoint; thought signatures handled |
| DeepSeek | `deepseek-flash`, `deepseek-v4-pro` | `DEEPSEEK_API_KEY` | Thinking mode with tools (reasoning is sent back as DeepSeek requires) |
| OpenRouter | `openrouter/<vendor>/<model>` | `OPENROUTER_API_KEY` | Hundreds of models behind one key |
| Ollama | `ollama/<model>` | none | Local models at `http://localhost:11434/v1` |
| Any OpenAI-compatible server | `<name>/<model>` | `api_key_env` | Declare it under `[providers.<name>]` |

For a tight budget, `deepseek-flash` (about $0.30 / $1.20 per million input / output tokens at peak hours,
half off-peak), `gemini-3.5-flash-lite` or `gemini-2.5-flash-lite` (and Gemini's free tier), and
`gpt-5.4-nano` are capable agent models at a small fraction of Opus prices. Prices in the built-in
catalog are from each provider's documentation on 2026-11-21 and change often: `/model` and `rein
doctor` show what rein assumes, and `[models."<id>"]` in the configuration corrects or adds entries. A
model without a known price is flagged and its cost reported as $0 rather than guessed.

Background work (memory extraction, contextual retrieval) uses a small model from the **same provider**
as your main model (`claude-haiku-5-5`, `gpt-5.4-nano`, `gemini-3.5-flash-lite`, `deepseek-flash`), so
conversation excerpts never go to a provider you didn't choose; set `model.small_model` to override.
`/model <id>` switches model (and provider) mid-session; sub-agents can use a different model via
`subagent.model`.

What depends on the provider:

| Capability | Claude | OpenAI-compatible providers |
|---|---|---|
| Tools, MCP, SQL, RAG, memory, sub-agents, hooks, permissions | ✔ | ✔ |
| Streaming, retries, parameter negotiation, cost tracking | ✔ | ✔ |
| Compaction | server-side (signed summary) | client-side summary |
| Old tool results cleared server-side (context editing) | ✔ | — (compaction keeps the window in budget) |
| Web search / web fetch | ✔ (server tools) | — |
| Knowledge-base citations | native `search_result` citations | passages sent as text with their source paths |
| Refusal fallbacks, per-message effort, thinking progress notes | ✔ | — |
| Images | ✔ | OpenAI, Gemini; others get a placeholder unless `vision = true` is configured |

**Keeping keys safe.** Keys are read from the environment first, then `<project>/.env` (only in a trusted
project), then `~/.rein/.env`. Values from `.env` files are handed to the provider clients directly and are **not**
exported to `os.environ`, so they never reach commands the agent runs; provider key variables are also
scrubbed from the environment of the bash tool (`shell.scrub_env`). Log lines are redacted. `rein keys` and
the startup banner warn when a `.env` file is readable by other users or isn't git-ignored. rein's own
`.gitignore` excludes `.env` and `.env.*`.

**What child processes can see.** This is environment hygiene, not isolation: every child runs as you, so
whatever your user account can read on disk (`~/.aws/credentials`, `~/.config/gh/hosts.yml`, an ssh key)
an approved command can read too. What each kind of child inherits from rein's environment:

| Child | Environment |
|---|---|
| `bash`, command auto-approved as read-only | yours, minus provider keys, minus every credential-like name (`*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*API_KEY*`, `*ACCESS_KEY*`, `*PRIVATE_KEY*`, `*CREDENTIAL*`, `SSH_AUTH_SOCK`, `KUBECONFIG`, ...), minus `shell.scrub_env_extra` |
| `bash`, command you approved (or allowed by a rule) | yours, minus provider keys (`shell.scrub_env`) and `shell.scrub_env_extra`: other credentials stay, since `gh` or `aws` may need them |
| hooks | yours, minus provider keys and `shell.scrub_env_extra` |
| stdio MCP servers | only the MCP SDK's short list (`HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM`, `USER`; on Windows `APPDATA`, `USERPROFILE`, `PATH`, ...) plus the server's own `env` table |

The name patterns are a heuristic: a credential in a variable called `FOO` passes. List such names in
`shell.scrub_env_extra` (fnmatch patterns such as `"AWS_*"`).

### Project trust

A repository can ship files that change what rein does by itself: `.rein/config.toml` (hooks, permission
rules and modes, `[providers]`/`base_url` endpoints), `.rein/permissions.local.json`, `.mcp.json` (servers
started at launch), `.env` (`REIN_*` settings, `ANTHROPIC_BASE_URL`) and `.rein/knowledge.db` (passages
the model would get as search results). Each of these could run programs, send your API key elsewhere or
feed the model text, so they take effect only in projects you trust. The first interactive start in such a
project asks; `rein trust` records it for headless runs (`rein trust --remove` withdraws it). Trust pins
the contents of these files (all but the knowledge index): when one changes afterwards, say a `git pull`
adds an MCP server or a hook, rein treats the project as untrusted again and asks. Until then
rein says which files it is ignoring, and "don't ask again" lasts for the session only. Your own `~/.rein/`
files always apply, and `AGENTS.md` and `.rein/commands/` are loaded regardless (they are text, not
settings); a project command never replaces one of yours with the same name.

## Using rein

### Interactive mode

Type a request and press Enter. The agent streams its answer, shows each tool call as `⏺ tool(args)` with a
`⎿` result summary (diffs for edits), and asks before anything with side effects.

| Input | Effect |
|---|---|
| `text` | Send a message. `Alt+Enter`, `Ctrl+J` or a trailing `\` inserts a newline. |
| `@path` | Attach a file (text, image) or directory listing; Tab completes paths (fuzzy). |
| `!command` | Run a shell command yourself; its output is added to the conversation. |
| `# note` | Save a long-term memory (choose project or user scope). |
| `/command` | Slash command (Tab completes; see below). |

| Key | Effect |
|---|---|
| `Esc` / `Ctrl+C` while working | Interrupt the turn (history stays valid; the model is told what it had said). |
| `Shift+Tab` | Cycle permission mode: default → accept edits → plan. |
| `Ctrl+C` twice / `Ctrl+D` | Exit (the session is saved and can be resumed). |
| `Ctrl+R`, `↑` | Search / recall history (with grey autosuggestions from history). |

Typing while the agent works is captured and pre-filled into your next prompt.

| Command | Purpose |
|---|---|
| `/help` | Commands and shortcuts |
| `/clear` | New conversation (memories are kept) |
| `/compact [focus]` | Summarize the conversation now, optionally telling the summarizer what matters |
| `/context` | Context usage bar, per-category breakdown, exact API token count |
| `/cost` | Tokens, cache hit rate and cost, broken down by model and purpose |
| `/model [id]`, `/effort [level]`, `/mode [mode]` | Inspect or change the model, reasoning effort, permission mode |
| `/permissions`, `/tools`, `/mcp` | Inspect rules, available tools, MCP server status |
| `/memory [list\|search\|add\|forget\|pin\|extract]` | Manage long-term memory |
| `/index [paths] [--force]`, `/kb <query>` | Refresh the knowledge base; query it directly |
| `/sql` | List SQL connections |
| `/sessions`, `/resume [id]`, `/export [path]` | Session history, resume, Markdown export |
| `/init` | Have the agent write or improve `AGENTS.md` for the project |
| `/todos`, `/verbose`, `/doctor`, `/exit` | Task list, verbose tool output, diagnostics, quit |

**Custom commands:** any `*.md` file in `.rein/commands/` or `~/.rein/commands/` becomes `/<name>`; `$ARGUMENTS`
is replaced with what you type after the command. An optional front-matter `description:` shows in `/help`.

**Permission modes:** `default` asks before side effects; `accept-edits` applies file edits inside the project
without asking (except edits to `.git/`, `.rein/` and `.mcp.json`, which can make programs run later and
always ask); `plan` allows read-only tools only, and the agent presents a plan via `exit_plan_mode` for you
to approve (switching to accept-edits or default); `bypass` asks for nothing (deny rules still apply).

### Headless mode

```bash
rein -p "summarize the architecture of this repo"
```

```bash
git diff | rein -p "write a commit message for this diff" --output-format json
```

```bash
rein -p "run the tests and fix failures" --allow "bash(pytest:*)" --permission-mode accept-edits --max-turns 40
```

`--output-format` is `text` (final answer), `json` (result, session id, stop reason, tool calls, cost,
duration) or `stream-json` (every event as a JSON line). Piped stdin is attached to the prompt (rein waits up
to 3 s for its first byte, then reads to the end). Without an
interactive approver, any call that would need approval is refused and reported to the model, so runs never
hang. Exit code 0 means the turn ended normally.

### Web UI

```bash
rein web                   # opens the same agent in your browser; --port N, --no-open, -c / -r ID, -m ...
```

![rein web with the ops pack: a finished investigation, folded tool calls, and the incident board in the activity panel](docs/images/web-ops.png)

The page streams the reply as it is written, folds tool calls into one line per group ("Read 1 file,
searched for 1 pattern"; click to see each call, its output or diff), and asks for approvals in a card in
the thread: **Allow**, **Always allow** where a rule fits, or **Deny**, and typing in the box while a card
is open denies with your words as the instruction (Esc denies too). Plans from plan mode get **Start,
accepting edits** / **Start, asking for each edit** / **Keep planning**. The sidebar lists this project's
chats; the box below the reply shows the permission mode (click or Shift+Tab to cycle), and the model and
effort (click to change); Esc stops a turn. Every open tab shows the same conversation, and a tab that
reconnects gets it back, including a turn still running: the last 20 turns at once, earlier ones a page
at a time with **Show earlier messages** (the whole transcript stays stored; nothing is dropped). Light and dark follow the
system; it works down to phone width. Typing `/` in the box opens a command palette: `/new`, `/compact`,
`/model`, `/effort`, `/mode` and the prompt templates of the project and its pack (`!shell` and `#memory`
are in the terminal UI).

Around the chat is a small workbench, all of it local:

- **Projects.** A project is a folder on this machine. The switcher at the top of the sidebar opens
  another folder in the same `rein web`, and the open tabs follow it; a turn running in a project keeps
  running when you switch away. The list lives in `~/.rein/projects.json`, with each project's pack.
- **Artifacts** lists what rein produced here (postmortems, long outputs it saved, files it wrote or
  edited), with a preview and **Attach to chat**. **Library** browses the project's files the same way;
  files that look like secrets are listed but never shown or attached.
- **Plugins** shows the domain packs (switch the project's pack here), MCP servers and their tools, and
  the commands available in this project.
- **The activity panel** (the button at the top right, or Ctrl+/) has tabs for the **context** window
  (tokens by kind, tools, skills, runbooks; **Compact now**), the **incident** board when the ops pack is
  on, the **changes** this chat made as diffs, the chat's **sub-agents** (open one to read its whole
  transcript; the chat's own tool call links there too), the **audit** trail of this chat or project, and
  the **environment** (paths, model, pack, redaction, and the project's trust, which you can grant here).
- **Settings** (Ctrl+,): appearance (theme, reply font, chat width), your personal instructions
  (`~/.rein/AGENTS.md`), models and which API keys are present (masked; keys are set with `rein keys set`
  in a terminal), permissions (mode, the rules in force, and removing an "Always allow" you granted),
  usage and cost for 7, 30 or 90 days, and long-term memory (search, add, forget).

There are no accounts or billing: rein is a local tool, and costs are computed from token usage and the
model catalog's prices.

It is a local page for one person: rein listens on 127.0.0.1 only and prints a link with a per-run token
in its fragment (never sent over the network); the page keeps it in the browser's storage for that port
and sends it with every request. A request also has to name this server as its Host (DNS rebinding) and
its Origin (other sites), and the page renders everything the model writes as text, under a strict
Content-Security-Policy. Treat the link like a password, and restart rein to revoke it. There are no
new dependencies: the server is the standard library's asyncio, the page plain HTML, CSS and JavaScript.

The page's own tests drive it in Chromium (`tests/test_web_browser.py`, a separate CI job): install
`pip install -e ".[dev,browser]"` and `python -m playwright install chromium`, then run
`REIN_BROWSER_TESTS=1 pytest tests/test_web_browser.py` (set `REIN_CHROMIUM` to use a Chromium you
already have).

## Domain packs

A domain pack is a folder of plain files that makes rein good at one kind of work without changing its
code: instructions added to the system prompt, the extra tools it needs, permission rules, what to redact
before anything reaches the model, runbooks the agent can search, prompt templates (slash commands) and
starter prompts.

```bash
rein --pack ops            # this session; or `pack = "ops"` in a config file, or REIN_PACK=ops
rein web --pack ops        # the same in the browser (each other project keeps its own pack)
```

| Pack | For | Adds |
|---|---|---|
| `ops` | Production troubleshooting and on-call | `probe`, `log_search`, `incident`, `runbook` tools; 6 runbooks (disk full, service down, HTTP 5xx, crash-looping pods, CPU/memory, TLS/DNS); `/triage`, `/postmortem`, `/health`; refuses common spellings of `mkfs`, `shutdown`/`reboot`/`poweroff` and `kubectl delete namespace` (best-effort prefix rules, not a sandbox); redacts secrets; withholds images |
| `finance` | Reconciliations and variance analysis | Redacts card numbers (brand prefix, length and Luhn checked), IBANs (mod-97), SSNs and secrets; withholds images; a month-end runbook; `/reconcile`, `/variance` |
| `healthcare` | Working with clinical and patient data | Redacts SSNs, emails, phone numbers, record numbers and dates of birth; withholds images; a de-identification runbook; `/deidentify` |

**The ops pack.** `probe` runs a fixed catalogue of read-only diagnostics (`overview`, `disk`, `memory`,
`processes`, `ports`, systemd `failed_units`, `service` and `journal`, `docker_ps` and `docker_logs`,
`k8s_pods`, `k8s_events`, `k8s_describe` and `k8s_logs`, and `dns`, `tcp` and `http` checks), each a fixed
argument list with validated parameters and no shell; `http` probes ask every time, and `dns` and `tcp`
checks ask unless they target this machine. `log_search` reads plain or gzipped logs from the workspace or the
pack's log directories, filters by pattern, level and time window, and clusters similar lines into
signatures with counts and first/last timestamps, so 40,000 lines become the five errors that matter. The
`incident` tool keeps a board for the chat: severity, hypotheses with their status, evidence that supports
or refutes each, a timeline, and on resolution a blameless postmortem written to `.rein/incidents/`
(`/incident export` in the terminal, a button in the web panel). The agent is told to open an incident,
check the runbooks, gather evidence before acting, propose the smallest reversible change with its
rollback, and confirm the fix.

**Redaction.** The pack's `redact` kinds, plus any in the `redact` setting, are applied to every tool
result before it enters the transcript, to what the UI shows of it, to the audit trail, and to files
attached with `@`; the result line says what was redacted (`· redacted 2 card`). Kinds: `card` (a card
brand's prefix and length plus the Luhn digit), `iban` (mod-97), `ssn`, `email`, `phone`, `secrets` (API
keys and tokens of common services, private keys also when cut off, passwords in URLs, `Bearer` tokens,
`--password` values) and `assignments` (`password=...`, `PGPASSWORD=...`, `"api_key": "..."`; values that
look like code, such as `api_key=None` or `password = os.environ.get(...)`, are left alone so source files
stay intact). Packs can add their own patterns (checked when the pack loads: a pattern that can backtrack badly, such as
`(a+)+`, `(a|aa){0,500}` or `\w+\w+x`, is refused with the reason, and the timing check runs in a separate
process that is killed at a deadline; each pattern then sees one line of at most 8,192 characters at a time).
`images = "withhold"`, set by all three built-in packs, keeps images and PDFs from the model, in tool results
and `@` attachments alike, since patterns can't check them; where only the `redact` setting is used (no
pack), an attached image is sent and marked "not redacted". Every detector runs in linear time
(the tests time each one on hostile input). It is pattern matching, a safety net rather than a guarantee:
data the patterns don't recognize gets through, and a 16-digit identifier that looks like a card number is
redacted.

**Audit trail.** Every tool call is recorded in the session database with how it was authorized
(allowed by rule or classifier, approved once or always, denied by you or by a rule, blocked) and how it
ended (also when you interrupt it), with its label and input redacted value by value. `/audit` shows the session's trail in the terminal; the web panel shows a
chat's or the whole project's.

**Your own packs** go in `~/.rein/packs/<name>/` and override a built-in of the same name; a trusted
project can ship packs in `.rein/packs/` (they never replace one of yours or a built-in). `pack.toml`:

```toml
name = "payments"                       # lowercase, the folder name
title = "Payments support"
description = "Investigate failed payments."
tools = ["log_search", "incident", "runbook"]   # any of probe, log_search, incident, runbook
redact = ["card", "secrets"]
redact_patterns = [{ name = "merchant-id", regex = "MID-(?P<v>[0-9]{8})" }]  # group v: what to replace
log_dirs = ["/var/log/payments"]        # log_search reads here without asking
starters = ["Why did payments to ACME fail this morning?"]

[permissions]
deny = ["bash(psql:*)"]

[[prompts]]
name = "refund"
description = "Check whether a refund went through"
file = "prompts/refund.md"              # $ARGUMENTS is replaced with what follows /refund
```

with `instructions.md` next to it and runbooks as Markdown files in `runbooks/` (optional front matter gives
`title:` and `triggers:`; otherwise the first line is the title; symlinks are skipped). A project's own
`.rein/runbooks/` are read once the project is trusted. A malformed or missing pack stops rein with the
reason and how to choose another, rather than starting without its redaction and rules.

### Sessions and other subcommands

Every conversation is persisted. `rein -c` continues the latest session in the project, `rein -r <id>`
resumes a specific one (a unique prefix or suffix of the id is enough), and `/resume` offers a picker. A
resumed session keeps its model, effort and permission mode unless `-m`, `--effort` or `--permission-mode`
is given on the command line. One session runs one turn at a time: a turn holds a lease on it (renewed while
it runs, released at its end, lapsing 90 s after a crash), so a second terminal on the same session is
refused while a turn runs there, and one whose copy has fallen behind is told to resume it again rather
than overwrite newer messages or state.

```bash
rein sessions              # recent sessions for this project
rein index docs/ --force   # build or rebuild the knowledge index
rein memory search "deploy"
rein doctor                # keys per provider, model, ripgrep, DB, SQL/MCP connectivity, disabled betas
rein keys                  # API keys found (masked) and where; `rein keys set|unset <provider>`
rein trust                 # let this project's own config take effect (see Project trust)
rein config                # effective merged configuration as JSON
```

## What's inside

```text
           ┌──────────── frontends ─────────────┐
           │ TUI (prompt_toolkit + rich) · web  │   events ▲   approvals (in-band) ▼
           │ headless CLI · your code (library) │
           └─────────────────┬──────────────────┘
                             │
   ┌─────────────────────── Agent loop (core/agent.py) ───────────────────────┐
   │ stream → append (append-only) → run tools → append results → repeat       │
   │ stop reasons · fallbacks · refusals · pause_turn · output-limit recovery  │
   ├──────────────┬────────────────┬─────────────────┬────────────────────────┤
   │ ContextMgr   │ ToolExecutor   │ Permissions     │ Hooks                  │
   │ budget, edit │ validate, gate │ rules, modes    │ shell / python         │
   │ compaction   │ parallel, spill│ approvals       │ Pre/PostToolUse, Stop… │
   └──────┬───────┴───────┬────────┴─────────────────┴────────────────────────┘
          │               │
   ┌──────▼──────┐  ┌─────▼──────────────────────────────────────────────────┐
   │ Providers   │  │ Tools: files · bash · todo · plan · task (sub-agents)   │
   │ Anthropic · │  │ SQL · knowledge (RAG) · memory · MCP · web (server-side)│
   │ Chat Compl. │  └─────┬───────────────┬──────────────┬────────────────────┘
   └─────────────┘        │               │              │
                  SQLite state.db   .rein/knowledge.db   MCP servers
              sessions · usage · memory   FTS5 + vectors   stdio / HTTP
```

**Agent loop.** One user message may take many model calls. The loop streams each response, appends it,
executes client tool calls, and appends every result in a single user message (which keeps Claude making
parallel calls). It handles every stop reason deliberately: `tool_use`; `pause_turn` (server tools resumed
without an extra message); `max_tokens` (a truncated tool call is answered with an error instead of being
run, a truncated answer gets a continuation prompt); `refusal` (no tools run, partial output discarded);
`model_context_window_exceeded` (compact and continue). Server-side refusal **fallbacks** are enabled by
default; blocks from the declined attempt are never executed or echoed back. Interrupts at any point leave
a valid transcript (dangling tool calls are answered by appending, never by editing).

**Short-term memory and context management.** The conversation window is managed in three layers that
never rewrite earlier turns: oversized tool output is excerpted *before* it enters the transcript (the full
text is saved under `.rein/outputs/` for paging); the API's **context editing** clears old tool results
server-side in large batches (`clear_at_least`, so each cache rewrite pays for itself); and **compaction**
at the budget threshold uses the API's on-demand compaction (a signed summary block becomes the window's
first message), with a client-side summary as fallback. Token accounting is anchored on the API's own
`usage` and only estimates what was appended since, so it doesn't drift. Prompt caching uses an explicit
breakpoint on the static system prompt (shared across sessions), one on the per-session context, and
automatic caching of the conversation tail.

**Long-term memory.** Semantic memories (preferences, facts, procedures) live in SQLite with FTS5 and
optional embeddings, scoped to the user (all projects) or the project. Relevant memories are recalled into
each user turn automatically (hybrid relevance blended with importance and recency, never the same memory
twice per session); pinned and high-importance ones go into the system prompt. A background extractor
reviews recent turns with a small model using **structured outputs** and emits add/update/delete operations
against the related memories it was shown, so knowledge is merged rather than duplicated. Compaction
summaries are stored as episodic memories. The model can also call `memory_save`, `memory_search` and
`memory_delete`; secrets are refused.

**RAG.** `rag.paths` are indexed into `.rein/knowledge.db`: gitignore-aware walking, incremental updates
(mtime/size, then content hash; deletions detected), and structure-aware chunking (Markdown heading paths,
code split at definitions, line ranges kept). Retrieval fuses BM25 (FTS5) and vector similarity with
Reciprocal Rank Fusion and merges adjacent chunks into passages. `knowledge_search` returns Claude's native
**`search_result` blocks**, so answers carry real citations (`docs/runbook.md#L3-L12`) that the TUI lists as
sources. Embeddings: Voyage, any OpenAI-compatible endpoint (e.g. Ollama), local fastembed, or none
(BM25 still works well for code and exact terms). Optional Anthropic-style *contextual retrieval*.

**SQL.** Any SQLAlchemy URL, multiple named connections. `sql_schema` lists tables or shows columns, keys,
indexes and sample rows; `sql_query` runs one statement with a row cap and timeout. Safety is layered:
sqlglot walks the whole statement tree for the connection's dialect (so `WITH d AS (DELETE …) SELECT` is a
write, and anything unparseable counts as a write); read-only connections are read-only *in the database*
too (SQLite `mode=ro` + `query_only`, PostgreSQL/MySQL read-only transactions); reads always roll back;
writes need a writable connection and approval. On other backends (DuckDB, MSSQL, Snowflake, ...) nothing
but the classification stands between a `SELECT` and side effects (DuckDB's `read_csv('/any/file')`), so
reads ask there too; `sql_query(<connection>:read)` in `permissions.allow` grants them.

**Tools.** `read_file` (line numbers, ranges, images, PDFs; large files are streamed), `write_file`/`edit_file`
(must read first, refuse if the file changed on disk since, atomic writes, CRLF preserved, diff previews,
near-miss hints; a file keeps its encoding — UTF-8, BOM, UTF-16 or the system code page such as cp932 — and an
edit that can't be written losslessly is refused, never applied with replacement characters),
`glob`/`grep` (gitignore-aware, ripgrep with a bounded Python fallback), `bash` (fresh shell per call with the
working directory carried over, process-tree kill on timeout or interrupt, closed stdin, head/tail capture with
the full log spilled to disk; Git Bash on Windows), `todo_write`, `exit_plan_mode`, `task` (sub-agents), plus SQL, knowledge,
memory, **MCP** tools from any configured server (stdio or streamable HTTP, Claude-Code-compatible
`.mcp.json`), and Anthropic's **server-side web search and web fetch**. Read-only calls run in parallel.

**Sub-agents.** `task` launches a research sub-agent with a fresh context window, a research system prompt
and read-only tools, under plan-mode permissions with no approver (side effects are refused, never
prompted). Several can run in parallel; only their final reports enter the main context, and their cost
rolls up into the session.

**Permissions and hooks.** Rules like `bash(npm test:*)`, `edit_file(src/**)`, `web_fetch(domain:x.com)`
or `mcp__github__*`, with deny-first evaluation. Shell commands are read by a strict lexer that accepts
only a small, unambiguous subset of bash, and split at `&&`, `||`, `|`, `;`. Provably read-only commands
(`ls`, `git status`, `grep -n x file` …) run without asking. This is decided by an allowlist of programs,
each with the exact options it may take; file arguments are vetted like `read_file` paths, and any shell
expansion it can't evaluate means "ask". Every other part must be covered by a rule or approved. A command
outside the subset (`$(…)`, heredocs, comments, braces …) never matches a rule with a pattern, and dangerous
patterns get a warning and no "always allow" offer.
"Don't ask again" grants are saved per project (in a project you haven't trusted, for the session only).
Hooks follow the Claude Code contract (JSON on stdin, exit 2 blocks with stderr as the reason, or a JSON
`decision` / `hookSpecificOutput.permissionDecision`) for `SessionStart`, `UserPromptSubmit`, `PreToolUse`,
`PostToolUse` and `Stop`; Python callables can be registered too. A failing hook only warns, unless it sets
`on_error = "block"`: then a `PreToolUse` or `UserPromptSubmit` hook that crashes, times out, exits with
another code or answers something unreadable (invalid JSON, a non-object, an unknown decision) blocks.

**Observability.** Every API call is logged with tokens, cache reads/writes, cost (per model, including
fallback and compaction hops) and latency; `/cost` and `/context` read it. Logs go to
`~/.rein/logs/rein.log` with API keys redacted; MCP server stderr goes to its own log so it never corrupts
the screen.

## Configuration

Settings merge from `~/.rein/config.toml`, `<project>/.rein/config.toml` (commit it),
`<project>/.rein/config.local.toml` (personal), environment variables (also read from `.env` files) and CLI
flags. The project's own files apply once the project is trusted ([Project trust](#project-trust)).
**[`rein.example.toml`](rein.example.toml) documents every option.** The most common ones:

| Setting | Default | Notes |
|---|---|---|
| `model.name` | `claude-opus-5-5` | Any model id; the name picks the provider (see above), capabilities come from `rein/models.py` |
| `model.effort` | `medium` | `low` … `max`, mapped to each provider's reasoning setting; mid-session without a cache reset on Claude |
| `model.small_model` | same provider | Background work only (memory extraction, contextual retrieval) |
| `providers.<name>` | built-ins | `base_url`, `api_key_env`, `extra_body`, `headers`; declares OpenAI-compatible endpoints |
| `models."<id>"` | catalog | `provider`, `context_window`, `max_output`, `price_in`, `price_out`, `vision` |
| `context.budget_tokens` | `200000` | Working-set budget; compaction at `compact_at` (0.8) of it |
| `permissions.allow` / `deny` | `[]` | Rules; accumulate across config files |
| `rag.paths` | `[]` | Directories/files to index, e.g. `["docs", "README.md"]` |
| `sql.connections.<name>.url` | — | SQLAlchemy URL, `${VAR}` expanded; `read_only = true` by default |
| `hooks` | `[]` | `[[hooks]]` tables: `event`, `matcher`, `command`, `timeout_s` |
| `api.betas` | `true` | Master switch for Claude beta features (also `REIN_NO_BETAS=1`) |
| `shell.scrub_env` | `true` | Remove provider API keys from the bash tool's and hooks' environment |
| `shell.scrub_env_extra` | `[]` | More variable names (fnmatch patterns) to remove from commands and hooks |
| `pack` | none | Domain pack for new sessions (`ops`, `finance`, `healthcare` or your own); `--pack` and the web project list override it |
| `redact` | `[]` | Redaction kinds applied to every tool result, on top of the pack's; accumulate across config files |

Project instructions are read from `AGENTS.md`, `REIN.md` or `CLAUDE.md` at the project root and from
`~/.rein/AGENTS.md`. MCP servers come from `.mcp.json`, `.rein/mcp.json` or `~/.rein/mcp.json`
(`"command": "${REIN_PYTHON}"` runs Python servers with rein's own interpreter; `"trust": true` skips
approval prompts for that server).

## Design decisions

The points where this harness deliberately differs from a textbook agent loop. The full rationale is in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

1. **The harness owns the loop, the SDK owns the wire.** Streaming accumulation, typed errors and request
   serialization come from the SDK's `beta.messages.stream()` helper; the loop, approvals, context policy
   and rendering are rein's. No agent framework sits in between.
2. **The transcript is append-only.** On current Claude models, editing an earlier turn (deleting old tool
   results, rebuilding the system prompt, keep-tail compaction) invalidates later thinking blocks and the
   prompt cache. So the system prompt and tool list are frozen per session (and replayed byte-for-byte on
   resume), mode/date/effort changes are *appended* as mid-conversation system messages, reminders are
   text blocks after tool results, history repairs are appends, and pruning happens server-side.
3. **Server-side features first, local fallbacks second.** Compaction, tool-result clearing, refusal
   fallbacks, web search/fetch and citations are API features; rein uses them and degrades gracefully.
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

## Development

```bash
pip install -e ".[dev]"
```

```bash
pytest -q
```

```bash
make check                       # ruff, mypy and the test suite
```

The suite (335 tests) runs offline in about 20 seconds. Most tests drive the real agent loop with a scripted
`FakeProvider`; `tests/test_anthropic_provider.py` drives the real Anthropic SDK against a mocked HTTP
transport with hand-built SSE streams (request bodies and beta headers per model, stream parsing, cost
accounting across fallback and compaction hops, retries, mid-stream errors, feature renegotiation);
`tests/test_openai_compat.py` does the same for the OpenAI-compatible providers (per-provider request
shapes, DeepSeek reasoning echo, Gemini thought signatures, negotiation, retries, error mapping, and full
agent tool rounds through the router); `tests/test_review_fixes.py` and `tests/test_review2.py` pin the
defects found in the two external reviews ([REVIEW.md](REVIEW.md), [REVIEW-2.md](REVIEW-2.md));
`tests/test_mcp.py` talks to a real MCP server over stdio; `tests/test_tui.py` runs the `rein` binary in a
pseudo-terminal and checks the rendered screen through a VT100 emulator. `REIN_FAKE_SCRIPT=script.json`
runs the TUI against a scripted model for demos and manual testing.

```text
src/rein/
  cli.py, runtime.py        entry point; composition root
  config.py, models.py      layered settings; model capability + pricing catalog
  core/                     agent loop, executor, context, messages, events, sessions, permissions, hooks, prompts
  providers.py, credentials.py  provider profiles and model routing; API keys from env and .env files
  llm/                      provider protocol, router, Anthropic and OpenAI-compatible providers, fake provider
  tools/                    fs, shell, planning, sql, knowledge, memory, task (sub-agents), mcp, walk
  rag/                      chunking, embeddings, knowledge base
  memory/                   long-term memory store and extractor
  storage/                  SQLite with migrations
  ui/                       app, prompt, renderer, streaming markdown, dialogs, key watcher, commands
```

**Embedding rein:** `Runtime.create(...)` builds everything from configuration and `runtime.agent_for(session,
approver=...)` returns an `Agent` whose `run(prompt)` is an async iterator of typed events — the TUI and
the headless CLI are just two consumers. Add tools by subclassing `rein.tools.base.Tool` (a pydantic input
model and an async `run`) and registering them on `runtime.registry` before creating the agent.

## Limitations

- **Not verified against the live APIs in this build environment** (no credentials or network access to
  the providers were available). Claude request shapes follow the SDK's types; OpenAI, Gemini and DeepSeek
  shapes follow their documentation as of 2026-11-21. Both are pinned by mocked-transport tests, and
  parameters a model rejects are negotiated off at runtime. Run `rein doctor` and a short session with your
  key before relying on it, and set `api.betas = false` if a gateway in front of the Anthropic API rejects
  beta fields.
- OpenAI models use the Chat Completions API, so their reasoning is not carried between tool calls the way
  the Responses API would; that costs some quality and cached tokens on long tool loops.
- DeepSeek's vision support isn't enabled by default (its image input format wasn't verified); set
  `[models."deepseek-flash"] vision = true` to try it.
- No OS-level sandbox: run rein in a container or VM for untrusted work, unattended runs or anything shared,
  as with any coding agent. The shell classifier only decides which commands may skip the approval prompt;
  it is not a security boundary, and an approved command runs with your user's privileges and credentials.
- New credential files (`.env`, keys) are created owner-only: mode 0600 on POSIX, and on Windows a protected
  DACL for your user and SYSTEM (set with `icacls`; the write fails if it can't be set).
- The domain packs are working examples, not certified tooling: the finance and healthcare packs do not make
  rein compliant with PCI DSS, HIPAA or anything else, and redaction is pattern matching that can miss
  data it doesn't recognize. The ops pack's probes call the usual system tools (`df`, `ss`, `systemctl`,
  `journalctl`, `docker`, `kubectl`, ...) and say so when one isn't installed. An `http` probe asks every
  time, also for this machine (a local service can be an admin endpoint such as `kubectl proxy`, and its
  response goes to the model); `dns` and `tcp` checks of this machine run without asking. A `log_search` with a pattern runs in a separate process with a 30-second wall-clock
  deadline (killed when it passes or the turn is interrupted), after the same checks as pack patterns; that
  costs each such search a fraction of a second to start a Python process.
- Single-user by design: no accounts, billing, tenant isolation, OAuth client for protected MCP servers, provenance tracking
  of retrieved text, spend ceiling, dependency lockfile or task-level evaluation suite.
- Windows runs natively, with two requirements: the `bash` tool uses **Git Bash** (install Git for Windows, or
  point `shell.shell` at a `bash.exe`), and `ripgrep` is recommended (the Python grep fallback is slower).
  The pseudo-terminal TUI test is skipped on Windows; the rest of the suite is platform-neutral. On a
  timeout or interrupt, `taskkill /T` ends the shell's process tree; a background process whose shell has
  already exited is out of its reach (POSIX kills the whole process group). In Git Bash's mintty
  terminal, stdin looks like a pipe, so `rein -p` waits up to 3 s for piped input: add `< /dev/null`.
- Read-only git commands run without approval only where the repository's own configuration is provably
  inert (an allowlist of settings) and its git directory lies inside the workspace, so in a session
  started below the repository's top level (a package with its own `.rein/`) they ask. A secret
  committed and later deleted from the index can still appear in `git log -p` output.
- The `bash` tool always runs bash, also on macOS where the login shell is zsh. `shell.shell` can name
  another shell, but the read-only classifier models bash, so with any other shell every command asks.
- The Python grep fallback checks its deadline between files, so one pathological regex on a long line can
  run past it (Python's `re` can't be interrupted); ripgrep has no such issue.
- Vector search is exact brute force over a cached matrix: fine up to a few hundred thousand chunks; swap
  in an ANN index beyond that.
- The default Voyage model name (`voyage-4`) is configurable; check it against Voyage's current docs.

## License

MIT
