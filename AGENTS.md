# Working on rein

rein is a terminal agent harness for Claude and OpenAI-compatible APIs (OpenAI, Gemini, DeepSeek, ...). Source in `src/rein/`, tests in `tests/`, design notes in
`docs/ARCHITECTURE.md`.

## Commands
- Install for development: `pip install -e ".[dev]"`
- Tests: `pytest -q` (offline, ~20 s). TUI test only: `pytest -m tui`.
- Lint and format: `ruff check src tests examples` and `ruff format src tests examples`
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
  `tests/test_review2.py` (`test_r2_classifier_*`, `test_r2c_*`), `tests/test_review3.py` and
  `tests/test_gitcheck.py`.
- A project's own config files (`.rein/config.toml`, `.mcp.json`, `.env`, ...) take effect only when the
  project is trusted (`rein/trust.py`); keep anything that can run code or redirect requests behind it.

## Conventions
- Python 3.11+, type hints throughout, pydantic for tool inputs and config.
- New tools: subclass `tools.base.Tool`, register them in `runtime._build_registry`, add tests.
- Keep user-facing text short and concrete; tool descriptions say when to call the tool.
