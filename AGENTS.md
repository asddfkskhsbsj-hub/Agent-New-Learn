# Working on rein

rein is a local agent harness for Claude and OpenAI-compatible APIs (OpenAI, Gemini, DeepSeek, ...), with a
terminal UI, a browser UI (`rein web`) and a headless mode. Source in `src/rein/`, tests in `tests/` (one
module per subject), design notes in `docs/ARCHITECTURE.md`, the security model in `SECURITY.md`.

## Commands
- Install for development: `pip install -e ".[dev]"`
- Tests: `pytest -q` (offline, about a minute). TUI test only: `pytest -m tui`. Browser tests: see
  CONTRIBUTING.md.
- Lint and format: `ruff check src tests examples packaging .github/scripts` and `ruff format` on the same
- Type check: `mypy` (configured in pyproject.toml; keep it clean). Everything at once: `make check`.
- Run against a scripted model (no API key): `REIN_FAKE_SCRIPT=path/to/script.json rein`

## Rules that keep the harness correct
- The transcript is append-only. Never edit, reorder or delete earlier messages, the system prompt or the tool
  list of a running session; append system messages or reminder blocks instead (see ARCHITECTURE.md §3).
- Every `tool_use` must get a `tool_result` in the next user message, including on errors and interrupts.
- The core (`core/`, `llm/`, `tools/`) never prints or reads input: emit events; ask through the approver.
- Tool results must not mix `search_result` blocks with other block types.
- Request shapes live in `llm/anthropic_provider.py` and `llm/openai_compat.py`, provider quirks in
  `providers.py` profiles, per-model capabilities and prices in `models.py`; when an API changes, update them
  and the mocked-transport tests (`tests/test_anthropic_provider.py`, `tests/test_openai_compat.py`).
- Never put API keys in `os.environ` or logs; read them through `rein.credentials.Credentials`.
- The bash classifier's read-only verdict bypasses approval (also in plan mode and sub-agents). It is an
  allowlist (`tools/shell_policy.py`): to add a command, list exactly the options that can't execute
  programs, write files or read other files (getopt accepts abbreviations, so never prefix-match), and mark
  which arguments are files to vet. Commands are judged on `shell_policy.lex`, never on shlex: widen its
  subset only for syntax whose meaning bash and the classifier agree on. git commands also need
  `tools/gitcheck.repository_ok` (a repository's own config can run programs). Tests:
  `tests/test_shell_policy.py` (the tables of commands that must ask and must keep running) and
  `tests/test_gitcheck.py`.
- A command line the model chooses runs through `rein.sandbox.for_command`, with the read-only verdict that
  decided its approval (`tools/shell.py`); a project's config may make `shell.sandbox` stricter, never weaker
  (`config._sandbox_only_stricter`). Tests that need a process's pid find it on the host, never by a pid the
  command printed: in a PID namespace (`strict`) that names another process out here.
- A project's own config files (`.rein/config.toml`, `.mcp.json`, `.env`, `.rein/packs/`, ...) take effect
  only when the project is trusted (`rein/trust.py`); keep anything that can run code or redirect requests
  behind it.
- What a tool returns, shows or saves goes through the redactor (`rein/redact.py`, applied in the
  executor): the model's content, the UI's preview and display, the audit row, files a tool writes itself.
  Redaction detectors must stay linear in their input (`tests/test_redact.py` times them).
- A regular expression that comes from outside rein (a pack, the model) goes through `rein/regexsafe.py`
  before it runs, and is measured or run only in its killable worker process.
- Long-term memory stores nothing `rein/memory/guard.py` finds a secret in, on every write path, and
  checks before any text goes to an embedding API; what it reads back is masked.
- Text for an FTS5 index, and its queries, go through `rein/storage/fts.py` (SQL: `rein_fts`), so
  Chinese, Japanese and Korean stay searchable; a change to it needs a migration that rebuilds the indexes.

- A domain pack's claims are proven by its scenarios (`packs/builtin/<pack>/evals/*.toml`, run by
  `rein eval` and by `tests/test_evals.py`): a pack change comes with a scenario that fails without it. The
  exception is what the model never sees: a pack's `workspace` is the web UI's, proven by its own tests
  (`tests/test_reconcile_review.py`, the browser tests).
  Tool families a pack can name are in `tools/families.py`.
- Anything new that sends text to a service (a model, embeddings, a reranker) must be covered by
  `rein/residency.py`, so a pack with `models = "local"` (healthcare) keeps its text on this machine;
  consent comes only from rein home's `config.toml`.
- Domain computation is code with exact arithmetic, not the model's reading: `rein/reconcile.py` is pure
  (no I/O), money is integer minor units, and an input it can't read exactly or a match it can't make
  uniquely is reported, never rounded or guessed.

- A person's conclusions about a reconciliation (matches by hand, dispositions, sign-off) are append-only
  records (`decisions.jsonl`, `review.jsonl`) that the model has no tool to write. A signed-off report is
  closed: anything that changes it checks `reconcile_review.ensure_open` under `reconcile_review.write_lock`.
- The web page is ES modules in `web/static/js/` (see ARCHITECTURE.md §17): dependencies point one way, modules
  talk through the bus in `api.js`, and a domain's workbench is a `workspaces/<name>.js` built from
  `workspaces/kit.js` that registers with `shell.js`, named by `PackSpec.workspace` (listed in
  `packs.WORKSPACES`). What a workspace sends with a prompt is rebuilt by the server from its own data
  (`web/workspaces.py`, escaped), never taken from the page. Nothing in a workspace is shown only on hover.

## Conventions
- Python 3.11+, type hints throughout, pydantic for tool inputs and config.
- New tools: subclass `tools.base.Tool`, register them in `runtime._build_registry`, add tests.
- A fix comes with a test in the module of the subject it fixes; shared test helpers are in `tests/conftest.py`.
- Keep user-facing text short and concrete; tool descriptions say when to call the tool.
