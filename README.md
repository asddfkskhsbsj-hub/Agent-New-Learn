# Bosun

**A local agent harness for Claude, OpenAI, Gemini and DeepSeek: in your terminal, in your browser, or
headless.** Bosun reads and edits code, runs commands, queries databases and searches your documents,
asking before anything with side effects. Domain packs make it a specialist: `--pack ops` turns it into an
on-call troubleshooter with read-only probes, log clustering, an incident board and postmortems, with
secrets redacted before the model sees them and every tool call in an audit trail.

> **Status: beta (0.2.0).** Not yet on PyPI: install it from this repository. Expect configuration to change
> between minor versions until 1.0; each change is listed in [CHANGELOG.md](CHANGELOG.md).
> Bosun was called *rein* until 0.2.0: see [Coming from rein](#coming-from-rein).

![Bosun's web UI with the ops pack: an investigation, folded tool calls, and the incident board](docs/images/web-ops.png)

```text
 > fix the add function
⏺ I'll look at the calculator module first.
⏺ read_file(src/calc.py)
  ⎿  Read 2 lines
⏺ edit_file(src/calc.py)
╭─ Edit src/calc.py ───────────────────────────────────────────────╮
│       -    return a - b                                          │
│       +    return a + b                                          │
╰──────────────────────────────────────────────────────────────────╯
 ❯ 1. Yes
   2. Yes, and don't ask again for edits for the rest of this session
   3. No, and tell Bosun what to do differently
⏺ Fixed add() in src/calc.py:2 — it subtracted instead of adding.
── ⏵⏵ accept edits (shift+tab to cycle) ──────────── opus-5-5 · medium · ctx 2% · $0.04 ──
```

## What it does

- **One agent, three ways in.** A streaming terminal UI, `bosun web` (a local page with projects,
  artifacts, an activity panel, usage and settings), and `bosun -p` for scripts and CI.
- **Any of the major models.** The Anthropic Messages API with Claude's server-side compaction,
  context editing, citations and web search, and OpenAI-style Chat Completions for OpenAI, Gemini,
  DeepSeek, OpenRouter, Ollama, vLLM and LM Studio. The model name picks the provider.
- **Asks before it acts.** Edits, writes and commands need approval unless a rule you wrote allows them;
  only commands a strict allowlist proves read-only skip the prompt. A repository you clone can't change
  Bosun's behavior until you trust it, API keys are kept out of the commands it runs, and credentials in what
  it reads (logs, command output, config files) are redacted before the model sees them. An optional OS sandbox
  (bubblewrap on Linux, Seatbelt on macOS) keeps approved commands to the project, away from your
  credentials and off the network. See [SECURITY.md](SECURITY.md).
- **Domain packs, evaluated.** `ops` (probes, `log_search`, incident board, postmortems), `software` and
  `data` (`run_checks`: the project's tests, lint and build as a digest), `finance` (`reconcile`: two
  transaction files matched by rules in code, exact amounts, ambiguous items left for review, a tie-out per
  currency) and `healthcare` (a local model unless you allow a remote one; identifiers redacted in tables,
  JSON and YAML fields (FHIR included) and free text): instructions, tools, rules, redaction and runbooks in plain files, and your own packs the
  same way. `bosun eval` runs each pack's
  scenarios through the harness and checks the outcome, the permission decisions and what the model saw.
- **Long sessions that stay in budget.** Large tool output is cut before it enters the context, old tool
  results are cleared server-side, and the conversation is compacted automatically (or with `/compact`),
  all without rewriting history, so the prompt cache keeps working. Spend ceilings per session, day and
  month stop a turn before it costs more than you set (`--max-cost` for scripts).
- **Retrieval and memory.** Your documents are searched with BM25 keywords (Chinese, Japanese and Korean
  too) and embeddings, fused with Reciprocal Rank Fusion, with an optional reranker and HNSW index, and
  cited in answers; code is searched with `grep` (ripgrep, regex) and `glob`. Long-term memory recalls
  preferences and facts across sessions and refuses to store credentials.
- **The plumbing a real agent needs.** MCP servers, SQL with read-only enforced by the database,
  sub-agents, hooks compatible with Claude Code's, resumable sessions, and cost tracking per model.

It is about 28k lines of Python (88 modules) and a 3.3k-line web page, built on established libraries
(the Anthropic and MCP SDKs, SQLAlchemy and sqlglot, SQLite FTS5, pydantic, rich, prompt_toolkit), with
1,300+ offline tests and per-pack evaluation scenarios run on Linux, macOS and Windows.

## Quick start

Python 3.11 or later, and an API key for one provider (or a local Ollama server).

```bash
pipx install git+https://github.com/asddfkskhsbsj-hub/Bosun.git   # or: uv tool install git+…
```

To work on it instead: clone the repository and `pip install -e ".[dev]"` (see [CONTRIBUTING.md](CONTRIBUTING.md)).

```bash
bosun keys set anthropic          # stored in ~/.bosun/.env, owner-only; or: openai, gemini, deepseek, openrouter
```

```bash
bosun                             # in your project: the terminal UI
```

```bash
bosun web --pack ops              # the browser UI, as an ops troubleshooter
```

```bash
bosun -p "summarize the architecture of this repo"
```

`examples/` is a ready-made project with a SQLite shop database, documents to search and a demo MCP
server: `cd examples && bosun`, trust it when asked, then ask *Which product category had the most revenue
from shipped orders in 2026?* or *How does Ledgerly retry tax-provider calls? Cite the docs.*

| Provider | Models (examples) | Key |
|---|---|---|
| Anthropic | `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5` | `ANTHROPIC_API_KEY` |
| OpenAI | `gpt-5.4`, `gpt-5.4-mini`, `gpt-5.4-nano` | `OPENAI_API_KEY` |
| Google Gemini | `gemini-3.8-flash`, `gemini-3.5-flash-lite` | `GEMINI_API_KEY` |
| DeepSeek | `deepseek-flash`, `deepseek-v4-pro` | `DEEPSEEK_API_KEY` |
| OpenRouter, Ollama, any OpenAI-compatible server | `openrouter/<vendor>/<model>`, `ollama/<model>`, `<name>/<model>` | as configured |

## How it is built

```text
           ┌──────────── frontends ─────────────┐
           │ TUI (prompt_toolkit + rich) · web  │   events ▲   approvals (in-band) ▼
           │ headless CLI · your code (library) │
           └─────────────────┬──────────────────┘
                             │
   ┌─────────────────────── Agent loop (core/agent.py) ───────────────────────┐
   │ stream → append (append-only) → run tools → append results → repeat       │
   ├──────────────┬────────────────┬─────────────────┬────────────────────────┤
   │ ContextMgr   │ ToolExecutor   │ Permissions     │ Hooks                  │
   │ budget, edit │ validate, gate │ rules, modes    │ shell / python         │
   │ compaction   │ redact, audit  │ approvals       │ Pre/PostToolUse, Stop… │
   └──────┬───────┴───────┬────────┴─────────────────┴────────────────────────┘
          │               │
   ┌──────▼──────┐  ┌─────▼──────────────────────────────────────────────────┐
   │ Providers   │  │ Tools: files · bash · plan · task (sub-agents) · SQL ·  │
   │ Anthropic · │  │ knowledge (RAG) · memory · MCP · web · pack tools       │
   │ Chat Compl. │  └─────────────────────────────────────────────────────────┘
   └─────────────┘   SQLite: sessions, usage, memory, audit · knowledge index
```

The core never prints or reads input: every frontend consumes the same stream of typed events and
answers approvals in-band. The transcript is append-only, so the prompt cache and Claude's thinking blocks
stay valid, and every tool call gets a result, also on errors and interrupts.
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) explains each part and why it is built that way.

## Documentation

- [docs/GUIDE.md](docs/GUIDE.md): using Bosun: commands and keys, headless mode, the web UI, sessions,
  domain packs and writing your own, configuration, providers, platform notes.
- [SECURITY.md](SECURITY.md): what Bosun protects, how, what it doesn't, and how to report a problem.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how Bosun is put together, and why.
- [bosun.example.toml](bosun.example.toml): every configuration option.
- [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md): working on Bosun.

## Coming from rein

Bosun was called rein until 0.2.0. On its first start, Bosun moves `~/.rein` (keys, sessions, memory,
trusted projects, settings) to `~/.bosun`, unless `~/.bosun` already exists or `BOSUN_HOME` is set.
Three things are yours to change:

- a project's `.rein/` folder: rename it to `.bosun/`, then trust the project again (Bosun reminds you);
- environment variables: `REIN_*` is now `BOSUN_*` (`BOSUN_HOME`, `BOSUN_MODEL`, `BOSUN_PACK`, ...);
- the command: `rein` is now `bosun`, and `.reinignore` is now `.bosunignore`.

Reconciliation reports saved by rein still open. The full list of changes is in
[CHANGELOG.md](CHANGELOG.md).

## Limitations

Bosun is a single-user tool. Without `[sandbox]` an approved command runs with your privileges; the
optional sandbox covers the agent's commands on Linux and macOS but not hooks, MCP servers or Windows, so
use a container or VM for untrusted code or unattended runs. Provider request shapes are pinned by
mocked-transport tests, not exercised against the live APIs where Bosun was built: run `bosun doctor` and a
short session before relying on a provider. The domain packs are working examples, not compliance tooling;
redaction is pattern matching and can miss what it doesn't recognize. The full list is in
[SECURITY.md](SECURITY.md#known-gaps-and-why-they-stay) and
[docs/GUIDE.md](docs/GUIDE.md#platform-notes-and-limits).

## License

MIT. The web UI ships the IBM Plex typefaces, under the SIL Open Font License 1.1
([`src/bosun/web/static/fonts/OFL.txt`](src/bosun/web/static/fonts/OFL.txt)).
