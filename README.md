# rein

**A local agent harness for Claude, OpenAI, Gemini and DeepSeek: in your terminal, in your browser, or
headless.** rein reads and edits code, runs commands, queries databases and searches your documents,
asking before anything with side effects. Domain packs make it a specialist: `--pack ops` turns it into an
on-call troubleshooter with read-only probes, log clustering, an incident board and postmortems, with
secrets redacted before the model sees them and every tool call in an audit trail.

![rein web with the ops pack: an investigation, folded tool calls, and the incident board](docs/images/web-ops.png)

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
   3. No, and tell Rein what to do differently
⏺ Fixed add() in src/calc.py:2 — it subtracted instead of adding.
── ⏵⏵ accept edits (shift+tab to cycle) ──────────── opus-5-5 · medium · ctx 2% · $0.04 ──
```

## What it does

- **One agent, three ways in.** A streaming terminal UI, `rein web` (a local page with projects,
  artifacts, an activity panel, usage and settings, and for a domain pack that has one, a workspace of its
  own with the agent docked beside it), and `rein -p` for scripts and CI.
- **Any of the major models.** The Anthropic Messages API with every Claude feature (server-side
  compaction, context editing, citations, web search), and OpenAI-style Chat Completions for OpenAI, Gemini,
  DeepSeek, OpenRouter, Ollama, vLLM and LM Studio. The model name picks the provider.
- **Asks before it acts.** Edits, writes and commands need approval unless a rule you wrote allows them;
  only commands a strict allowlist proves read-only skip the prompt, and commands run in an OS sandbox
  (Linux, macOS) that keeps their writes in the project. A repository you clone can't change
  rein's behavior until you trust it, and API keys never reach the commands it runs.
  See [SECURITY.md](SECURITY.md).
- **Domain packs, evaluated.** `ops` (probes, `log_search`, incident board, postmortems), `software` and
  `data` (`run_checks`: the project's tests, lint and build as a digest), `finance` (`reconcile`: two
  transaction files matched by rules in code, exact amounts, ambiguous items left for review, a tie-out per
  currency, then worked to sign-off in the reconciliation workspace: every open item explained with a reason,
  a sign-off pinned to the report, a workpaper) and `healthcare` (a local model unless you allow a remote one; identifiers redacted in tables
  and free text): instructions, tools, rules, redaction and runbooks in plain files, and your own packs the
  same way. `rein eval` runs each pack's
  scenarios through the harness and checks the outcome, the permission decisions and what the model saw.
- **Long sessions that stay in budget.** Large tool output is cut before it enters the context, old tool
  results are cleared server-side, and the conversation is compacted automatically (or with `/compact`),
  all without rewriting history, so the prompt cache keeps working.
- **Retrieval and memory.** Your documents are searched with BM25 keywords (Chinese, Japanese and Korean
  too) and embeddings, fused with Reciprocal Rank Fusion, with an optional reranker and HNSW index, and
  cited in answers; code is searched with `grep` (ripgrep, regex) and `glob`. Long-term memory recalls
  preferences and facts across sessions and refuses to store credentials.
- **The plumbing a real agent needs.** MCP servers, SQL with read-only enforced by the database,
  sub-agents, hooks compatible with Claude Code's, resumable sessions, and cost tracking per model.

It is about 27k lines of Python (87 modules) and a 3.6k-line web page (ES modules, no build step), built on established libraries
(the Anthropic and MCP SDKs, SQLAlchemy and sqlglot, SQLite FTS5, pydantic, rich, prompt_toolkit), and
small enough to read end to end.

## Quick start

Python 3.11 or later, and an API key for one provider (or a local Ollama server).

```bash
pip install -e .                 # or: pipx install . / uv tool install .
```

```bash
rein keys set anthropic          # stored in ~/.rein/.env, owner-only; or: openai, gemini, deepseek, openrouter
```

```bash
rein                             # in your project: the terminal UI
```

```bash
rein web --pack ops              # the browser UI, as an ops troubleshooter
```

```bash
rein -p "summarize the architecture of this repo"
```

`examples/` is a ready-made project with a SQLite shop database, documents to search and a demo MCP
server: `cd examples && rein`, trust it when asked, then ask *Which product category had the most revenue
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

- [docs/GUIDE.md](docs/GUIDE.md): using rein: commands and keys, headless mode, the web UI, sessions,
  domain packs and writing your own, configuration, providers, platform notes.
- [SECURITY.md](SECURITY.md): what rein protects, how, what it doesn't, and how to report a problem.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how rein is put together, and why.
- [rein.example.toml](rein.example.toml): every configuration option.
- [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md): working on rein.

## Limitations

rein is a single-user tool. Its commands run in an OS sandbox on Linux (bubblewrap) and macOS, which keeps
writes inside the project and read-only commands offline and away from your credentials; Windows has none,
and hooks and MCP servers run unsandboxed. It limits mistakes, not hostile code: use a container or VM for
untrusted code or unattended runs. Provider request shapes are pinned by
mocked-transport tests, not exercised against the live APIs where rein was built: run `rein doctor` and a
short session before relying on a provider. The domain packs are working examples, not compliance tooling;
redaction is pattern matching and can miss what it doesn't recognize. The full list is in
[SECURITY.md](SECURITY.md#known-gaps-and-why-they-stay) and
[docs/GUIDE.md](docs/GUIDE.md#platform-notes-and-limits).

## License

MIT
