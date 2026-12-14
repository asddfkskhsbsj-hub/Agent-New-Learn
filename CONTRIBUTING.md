# Contributing

## Set up

```bash
pip install -e ".[dev]"
```

```bash
make check                 # ruff check, ruff format --check, mypy, and the test suite
```

The suite runs offline in about a minute: most tests drive the real agent loop with a scripted `FakeProvider`,
and the provider tests drive the real SDKs against a mocked HTTP transport. Run against a scripted model by
hand with `BOSUN_FAKE_SCRIPT=path/to/script.json bosun` (or `bosun web`; `BOSUN_FAKE_DELAY` sets the seconds
between streamed chunks).

Before changing the agent loop, tools, permissions or providers, read [AGENTS.md](AGENTS.md): it lists
the rules that keep the harness correct (an append-only transcript, a result for every tool call, the
read-only classifier as an allowlist, project trust), and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
explains why they exist.

## Tests

Tests live in `tests/`, one module per subject, named after what they protect: `test_shell_policy.py` (the
read-only classifier: the commands that must ask and the ones that must keep running), `test_shell.py`
(running commands), `test_gitcheck.py`, `test_fs.py`, `test_permissions.py`, `test_trust.py`,
`test_agent_loop.py`, `test_anthropic_provider.py`, `test_openai_compat.py`, `test_redact.py`, `test_mcp.py`
(a real MCP server over stdio), `test_packs_ops.py`, `test_web.py`, `test_web_panels.py`, and so on. A fix
comes with a test in the module of the subject it fixes; shared helpers (`tool_ctx`, `runtime_ctx`,
`workspace`, `git`, the `POSIX` and `needs_git` marks) are in `tests/conftest.py`.

Two kinds of tests need more than Python:

- `tests/test_tui.py` runs the `bosun` binary in a pseudo-terminal (POSIX only).
- `tests/test_web_browser.py` drives `bosun web` in Chromium. Install `pip install -e ".[dev,browser]"`
  and `python -m playwright install chromium`, then run `BOSUN_BROWSER_TESTS=1 pytest
  tests/test_web_browser.py` (set `BOSUN_CHROMIUM` to use a Chromium you already have).

On Windows about 330 tests are skipped: most of the classifier's tables and the shell tests depend on
POSIX paths, signals and process groups, and the TUI test needs a pseudo-terminal. The Windows-specific
tests (Git Bash discovery, MSYS path conversion, console code pages, owner-only DACLs) run there.

## Continuous integration

Every push and pull request runs the suite on Ubuntu, Windows and macOS (Python 3.11 and 3.13), lint and
type checks, the browser tests, and a packaging check that builds the wheel and source distribution,
installs the wheel into a clean environment and checks that the `bosun` command, the web UI's files and
the built-in packs are in it and the regex-check worker starts from it.

## Changes

Keep a pull request to one change, describe what it changes and how you checked it, and leave the
history inside it as it is: pull requests are squash-merged, so `main` gets one commit per change.
