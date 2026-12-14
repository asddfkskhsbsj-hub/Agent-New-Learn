# Working on Bosun

Bosun is a local agent harness for Claude and OpenAI-compatible APIs (OpenAI, Gemini, DeepSeek, ...), with a
terminal UI, a browser UI (`bosun web`) and a headless mode. Source in `src/bosun/`, tests in `tests/` (one
module per subject), design notes in `docs/ARCHITECTURE.md`, the security model in `SECURITY.md`.

## Commands
- Install for development: `pip install -e ".[dev]"`
- Tests: `pytest -q` (offline, about a minute). TUI test only: `pytest -m tui`. Browser tests: see
  CONTRIBUTING.md.
- Lint and format: `ruff check src tests examples` and `ruff format src tests examples`
- Type check: `mypy` (configured in pyproject.toml; keep it clean). Everything at once: `make check`.
- Run against a scripted model (no API key): `BOSUN_FAKE_SCRIPT=path/to/script.json bosun`

## Rules that keep the harness correct
- The transcript is append-only. Never edit, reorder or delete earlier messages, the system prompt or the tool
  list of a running session; append system messages or reminder blocks instead (see ARCHITECTURE.md §3).
- Every `tool_use` must get a `tool_result` in the next user message, including on errors and interrupts.
- The core (`core/`, `llm/`, `tools/`) never prints or reads input: emit events; ask through the approver.
- Tool results must not mix `search_result` blocks with other block types.
- Request shapes live in `llm/anthropic_provider.py` and `llm/openai_compat.py`, provider quirks in
  `providers.py` profiles, per-model capabilities and prices in `models.py`; when an API changes, update them
  and the mocked-transport tests (`tests/test_anthropic_provider.py`, `tests/test_openai_compat.py`).
- Never put API keys in `os.environ` or logs; read them through `bosun.credentials.Credentials`.
- The bash classifier's read-only verdict bypasses approval (also in plan mode and sub-agents). It is an
  allowlist (`tools/shell_policy.py`): to add a command, list exactly the options that can't execute
  programs, write files or read other files (getopt accepts abbreviations, so never prefix-match), and mark
  which arguments are files to vet. Commands are judged on `shell_policy.lex`, never on shlex: widen its
  subset only for syntax whose meaning bash and the classifier agree on. git commands also need
  `tools/gitcheck.repository_ok` (a repository's own config can run programs). Tests:
  `tests/test_shell_policy.py` (the tables of commands that must ask and must keep running) and
  `tests/test_gitcheck.py`.
- Commands the agent runs go through `Bash.execute`, so the OS sandbox (`bosun/sandbox.py`) applies to
  them; `[sandbox]` is read from Bosun home's `config.toml` only, and an `auto_allow` verdict needs the
  network off. Live tests in `tests/test_sandbox.py` run wherever bubblewrap or sandbox-exec works.
- A project's own config files (`.bosun/config.toml`, `.mcp.json`, `.env`, `.bosun/packs/`, ...) take effect
  only when the project is trusted (`bosun/trust.py`); keep anything that can run code or redirect requests
  behind it.
- What a tool returns, shows or saves goes through the redactor (`bosun/redact.py`, applied in the
  executor): the model's content, the UI's preview and display, the audit row, files a tool writes itself.
  Redaction detectors must stay linear in their input (`tests/test_redact.py` times them).
- A regular expression that comes from outside Bosun (a pack, the model) goes through `bosun/regexsafe.py`
  before it runs, and is measured or run only in its killable worker process.
- Long-term memory stores nothing `bosun/memory/guard.py` finds a secret in, on every write path, and
  checks before any text goes to an embedding API; what it reads back is masked.
- Text for an FTS5 index, and its queries, go through `bosun/storage/fts.py` (SQL: `rein_fts`), so
  Chinese, Japanese and Korean stay searchable; a change to it needs a migration that rebuilds the indexes.

- A domain pack's claims are proven by its scenarios (`packs/builtin/<pack>/evals/*.toml`, run by
  `bosun eval` and by `tests/test_evals.py`): a pack change comes with a scenario that fails without it.
  Tool families a pack can name are in `tools/families.py`.
- Anything new that sends text to a service (a model, embeddings, a reranker) must be covered by
  `bosun/residency.py`, so a pack with `models = "local"` (healthcare) keeps its text on this machine;
  consent comes only from Bosun home's `config.toml`.
- Domain computation is code with exact arithmetic, not the model's reading: `bosun/reconcile.py` is pure
  (no I/O), money is integer minor units, and an input it can't read exactly or a match it can't make
  uniquely is reported, never rounded or guessed.

## Conventions
- Python 3.11+, type hints throughout, pydantic for tool inputs and config.
- New tools: subclass `tools.base.Tool`, register them in `runtime._build_registry`, add tests.
- A fix comes with a test in the module of the subject it fixes; shared test helpers are in `tests/conftest.py`.
- Keep user-facing text short and concrete; tool descriptions say when to call the tool.
