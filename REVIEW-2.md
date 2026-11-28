# Second external review of rein — 2026-11-21

An independent review of rein 0.1.0 as delivered in `rein (1).zip` (108 files), done in a fresh session
with no memory of earlier work. It builds on the first external review (`REVIEW.md`) and judges the code
as it stands now. The runtime target is the owner's machine: **native Windows**, Python 3.11–3.13, with the
package versions from their `pip list` (anthropic 2.11.0, httpx2 2.16.2, mcp 2.3.0, pydantic 2.14.4, rich
15.0.0, prompt_toolkit 3.0.53, SQLAlchemy 2.1.9, sqlglot 30.33.0, numpy 2.4.6).

## Method

- Committed the untouched upload as a git baseline, so every change is a reviewable diff.
- Built environments pinned to the owner's versions on Python 3.13 and 3.11. Baseline: 240 tests pass on
  both, and ruff and mypy are clean.
- Read every source, test, example and documentation file. Checked every Anthropic request field, beta
  header, stream event and exception class against the installed **anthropic 2.11.0** (the first review
  checked 2.12; all names exist in 2.11.0 as well). Checked the MCP client calls against **mcp 2.3.0** and
  the HTTP client calls against **httpx2 2.16.2**.
- Reproduced each suspected defect with a script or a failing test before fixing it.

## Verdict

The core design is still sound: append-only transcript, in-band approvals, explicit stop-reason handling,
feature negotiation, and SQL safety backed by the database. The defects that remain sit at the edges.
The worst is a silent **data-loss** bug in `edit_file` for files that aren't UTF-8. There are also
several ways to **read secrets or files outside the project without approval**, and the shell tool doesn't
work on the owner's platform, native Windows.

## Findings

Severity reflects real-world impact. **High**: data loss, a crossed security boundary, or a core feature
broken on the target platform. **Medium**: a wrong result, or a security weakness that needs an unusual
setup. **Low**: robustness or maintainability.

### High

| ID | Where | Problem and failure scenario |
|---|---|---|
| H1 | `tools/fs.py` | **`edit_file` corrupts every file that isn't UTF-8, and reports success.** Files are decoded with `errors="replace"` and written back as UTF-8, so every undecodable byte becomes U+FFFD. Reproduced: editing line 2 of a Shift-JIS (cp932) file destroyed the Japanese text on line 1. Legacy encodings (cp932, GBK, cp1252) are common on Windows. `write_file` can lose data the same way, by writing back the U+FFFD characters the model saw in `read_file` output. |
| H2 | `tools/shell.py` | **The read-only classifier auto-approves reads of secrets and of files outside the project.** This applies in every mode, including plan mode and sub-agents, which have no approver. Each of these was reproduced as `allow`: `cat $HOME/x` and `cat $HISTFILE` (variables are never expanded, and a token without `/` isn't checked at all); `cat .e*`, `cat .en?`, `grep KEY .*` and `cat .{e,x}nv` (globs and braces slip past the secret-name check); `cd $HOME && cat .bash_history` (a `cd` to a variable counts as staying inside the project); `jq -n env` and `jq -n '$ENV'` (prints the whole environment, the same leak as `printenv`, which was removed in the first review); `date -f FILE` (prints the file's lines inside its error messages). On Windows, `cat 'C:\Users\me\x'` and `..\..\x` skip the path check, and `.ENV` slips past the secret check on case-insensitive file systems. |
| H3 | `tools/shell.py`, `core/hooks.py` | **The bash tool is broken on native Windows.** It runs the command through `cmd.exe` while the model writes bash. `cd` is never tracked, so the working directory never persists. A timeout or interrupt kills only the shell, not its child processes. Output is decoded as UTF-8 only, so the console code page (for example cp932) comes out garbled. Hooks have the same kill problem. |

### Medium

| ID | Where | Problem and failure scenario |
|---|---|---|
| M1 | `tools/fs.py` | **Accept-edits mode can escalate itself.** Edits inside the project are auto-approved, including `.git/config`, where `core.fsmonitor` makes the auto-approved `git status` run any program. The same goes for `.rein/config.toml` and `permissions.local.json` (an allow-all rule for bash, or hooks), and `.mcp.json` (servers start at the next launch). A prompt injection could turn "accept edits" into arbitrary code execution without ever asking. |
| M2 | `core/agent.py`, `ui/app.py` | **A permission mode leaks into other sessions.** Every `Agent` subscribes to the runtime's shared `PermissionEngine` and never unsubscribes. After `/clear` or `/resume`, the stale agents still save the current mode into their own sessions. Example: switch to bypass in session B, and session A gets `permission_mode = "bypass"` saved; `rein -r A` later starts in bypass. |
| M3 | `runtime.py` | **Sub-agents skip the user's `PreToolUse`/`PostToolUse` hooks.** They get an empty `HookManager`, so a policy hook such as `examples/hooks/guard_bash.py` doesn't apply to their shell commands. |
| M4 | `runtime.py` | **Two MCP tools whose names collide after sanitizing crash rein at startup** (`ValueError: duplicate tool name`). Example: a server that offers both `a.b` and `a_b`. |
| M5 | `core/session.py` | **Session ids can collide.** An id is the time to the second plus 4 hex digits. Up to four sub-agents are created in the same second, so a collision is rare but bound to happen over time; when it does, the INSERT fails and the sub-agent crashes. |
| M6 | `core/agent.py` | **An effort change can silently stop applying.** On Claude it travels as a per-message marker, so after `/model` to an OpenAI-compatible model, or after the API rejects per-message effort, the request keeps the old effort while the status line shows the new one. |
| M7 | `core/agent.py`, `core/context.py` | **Compaction that fails is retried on every tool round of the turn,** costing a failing request and a warning each time. Also, overflow recovery sends the oversized window to the summarizer unchanged, so when the window really exceeds the model's context (a small local model, say), recovery can't succeed. |
| M8 | `cli.py` | **Windows headless mode:** piped stdin is ignored (`git diff \| rein -p …` loses the diff), and writing the answer to a redirected stdout can fail with `UnicodeEncodeError` (cp932), crashing at the very end. |
| M9 | many | **Text files are read with the locale codec on Windows** (cp932 on Japanese Windows): `AGENTS.md`/`CLAUDE.md` project instructions, `.gitignore` patterns, custom commands, `.mcp.json`, permission grants. Non-ASCII content is garbled or fails to load. |
| M10 | `core/permissions.py`, `tools/fs.py` | **On Windows, "don't ask again" for a path outside the project never takes effect.** The suggested rule is a Windows path (`C:\…/**`), and the matcher only treats `~` and `/` as absolute. Also, `glob` offered a `grep(...)` rule, which can never match a glob call. |
| M11 | `tools/fs.py`, `ui/app.py` | **Unbounded work.** `read_file` and `@file` read the whole file into memory even with `offset`/`limit` (a multi-GB log). The Python grep fallback (the default on Windows without ripgrep) has no timeout, can't be cancelled, and reads every file whole. |
| M12 | `tools/base.py`, `tools/shell.py` | **`Path.expanduser()` raises `RuntimeError` for `~-`, `~+` and unknown users**, so such a path fails with a confusing internal error instead of a clear verdict. |
| M13 | `llm/anthropic_provider.py` | **A structured-output rejection disables effort for the session.** If the API rejects `output_config.format` (for example the schema of a background request to the small model), the generic `output_config` signature disables `effort` for every model in the process. |

### Low

- SQLite read-only connections build a URI by string concatenation, which breaks for paths containing
  `?`, `#` or `%`.
- The hook payload is UTF-8 with `ensure_ascii=False`, so a Python hook on Windows that reads stdin with the
  locale codec breaks on non-ASCII prompts.
- `/model` keeps the server-side web tools of the session's first model: wrong tool versions for older
  Claude models, and none at all when the session started on a non-Claude model.
- `ProviderRouter.close()` stops at the first backend that fails to close. The OpenAI-compatible provider
  doesn't handle a server that ignores `stream: true` and answers with plain JSON, or `httpx2.DecodingError`.
- Memory extraction fails on JSON wrapped in a code fence (common in JSON mode) and on a top-level array.
- A failed log rollover on Windows (two rein processes share `rein.log`) prints a traceback into the TUI.
- `rein index PATHS` without `[rag]` ignores keys in `.env`, doesn't create `.rein/.gitignore`, and leaks
  the index handle; `rein memory forget abc` exits with a traceback.
- ripgrep's secret-directory exclusions don't match the shared list in `tools/walk.py`.
- The `cwd` marker of the bash tool was appended after the command, so `exit N` or a trailing `\` lost it.
- `PostToolUse` hook feedback is dropped for multi-block results; a permission-mode note scheduled by a
  mid-turn compaction waits until the next user turn.

## Resolution

Every finding below is fixed and pinned by a regression test in `tests/test_review2.py`. Run against the
original code, 60 of those tests fail; the rest guard behaviour that must keep working, such as ordinary
read-only commands still running without a prompt.

| ID | Fix |
|---|---|
| H1 | New `rein/textio.py`. A file is decoded with the first codec that fits strictly: a byte-order mark (UTF-8 or UTF-16) decides, then UTF-8, then the system's preferred encoding (cp932 on Japanese Windows). Edits are written back in that same codec. A file that fits none keeps its bytes (`surrogateescape`) and accepts only ASCII-only edits. An edit that can't be encoded, or a rewrite that would write back U+FFFD over undecodable bytes, is refused with a clear message. `read_file` names a non-UTF-8 encoding. No lone surrogate reaches the transcript, a diff or the terminal. |
| H2 | The classifier is now an allowlist (`tools/shell_policy.py`, the result of the independent review below). A command auto-runs only when all of these hold: its program is a bare name that resolves outside the workspace; no token holds an expansion the classifier can't evaluate; every option is listed for that command (abbreviations count as unknown); and every file it reads, whether an operand, a `-f FILE` value or a `< file` redirect, passes `read_file`'s checks. Globs are expanded as bash expands them and every match must pass, bracket expressions are refused, and after a `cd` later commands are judged against every directory they may run in. Version and help flags ask too: `pytest -h` imports `conftest.py`. Since round 2, commands are judged on a strict lexer for an unambiguous subset of bash instead of shlex (see below). |
| H3 | The bash tool runs real bash everywhere. On Windows that is Git Bash: `shell.shell`, else the usual install locations, else the copy next to `git.exe` (found by an absolute-PATH lookup, never in the current directory), and never the WSL launcher. If no bash is found, the tool returns a clear error. The working directory is recorded by an `EXIT` trap (`pwd -W` on Git Bash), so it survives `exit N`. On POSIX the whole process group is ended on timeout or interrupt, even after the shell itself has exited. On Windows `taskkill /T` ends the tree while the shell runs (a known limit: a background child whose shell already exited is out of its reach). The deadline also covers a command that closed its output early. Output is decoded as UTF-8, else in the ANSI or OEM code page. |
| M1 | Writes into `.git/`, `.rein/` and `.mcp.json` carry a warning, so accept-edits mode always asks for them; the shell routes around it (`sed --in`) are closed by the allowlist. Bypass mode and explicit allow rules still apply. |
| M2 | `Agent.detach()` unsubscribes from the shared engine; the TUI calls it whenever it replaces the agent (`/clear`, `/resume`). |
| M3 | Sub-agents run the user's `PreToolUse`/`PostToolUse` hooks; prompt and session hooks stay with the lead agent. |
| M4 | A duplicate MCP tool name is skipped with a log warning. |
| M5 | Session creation draws a new id when the INSERT hits a collision. |
| M6 | When the per-message effort marker isn't applicable (another provider, or the marker negotiated off), the current effort is sent top-level. |
| M7 | A failed automatic compaction isn't retried for the rest of the turn. Client compaction retries a window that doesn't fit with clipped user-side content; assistant turns stay byte-identical, so their thinking stays valid. A permission-mode note scheduled by a mid-turn compaction is sent in the same turn. |
| M8 | Piped stdin on Windows is read by a thread with the same grace period, and decoded as UTF-8 or the locale encoding. stdout and stderr never raise on unencodable text; redirected output on Windows is UTF-8. |
| M9 | Every config and instruction file is read with an explicit encoding: UTF-8 (TOML/JSON accept a byte-order mark), or through `textio` for instruction files. |
| M10 | Absolute rules match Windows paths (forward slashes, case-insensitive) and the directory itself. `glob` and `grep` suggest rules under their own names. |
| M11 | Files above 16 MB are streamed by `read_file`, with over-long lines cut; `@file` reads at most 400 KB. ripgrep output is capped while it streams. The Python fallback has a deadline, a stop flag set on cancellation, and an 8 MB per-file cap; it skips symlinks that lead out of the project. |
| M12 | `paths.expand_user` returns None for `~-`, `~+` and unknown users, and every caller treats that as "unknown location" (`additional_dirs` included). |
| M13 | When the request carried `output_config.format`, only a message naming effort itself disables effort. |
| Low | The SQLite read-only connection uses `Path.as_uri()` and a connection factory, and user-supplied `file:` URIs work again. Hook payloads are ASCII JSON. `/model` updates the server tools. The router closes every backend. The OpenAI-compatible provider accepts plain-JSON answers and retries on decoding errors. Memory extraction tolerates code fences. A failed log rollover is silent. `rein index` uses the `.env` keys and creates `.rein/.gitignore`. `rein memory forget abc` no longer crashes. ripgrep's secret-directory exclusions use the shared list. `PostToolUse` feedback reaches multi-block results. |

## Independent review rounds

Independent reviewers then read the result:

- in round 1, one took the agent loop, providers, runtime and CLI, the other the shell, file tools and
  permissions;
- in round 2, a third attacked the shell classifier and the trust gate;
- in round 3, one attacked the classifier again, and one reviewed everything changed since the baseline;
- in round 4, the same two checked the round-3 fixes and attacked the code they changed;
- in round 5 they did so again, and CI ran the suite on real Windows and macOS runners;
- in round 6 they checked the round-5 fixes, and the High and Medium findings were fixed;
- in round 7 they checked those fixes; the High and Medium findings were fixed, and at the owner's
  request the reviews ended there.

Every claim was re-run on the current code before anything was changed; all reproduced except where
noted.

**Round 1, agent loop, providers and runtime**

- **High**, a regression of M8: the Windows stdin thread held the `BufferedReader` lock, and CPython aborted at
  shutdown (exit 134). It now reads a duplicated descriptor with `os.read`.
- **High**: on `-c`/`-r`, saved session state overrode explicit flags, so `rein -c --permission-mode plan`
  could run in bypass. Explicit `-m`, `--effort` and `--permission-mode` now win.
- **Medium**: the effort shown and the effort sent could differ after a compaction or after system messages
  were negotiated off. Effort markers are now always queued, and compaction folds the current effort into
  the top level.
- **Medium**: a `.env` with a BOM or in UTF-16 (PowerShell 5's `>`) hid its keys. It is now decoded through
  `textio`.
- **Smaller fixes:**
  - `!command` after a killed session left a dangling tool round (`!command` runs a shell command typed by
    the user).
  - A compaction back-off is now lifted when a compaction succeeds.
  - Sub-agents no longer get a plan-mode note.
  - A failed log rotation no longer stops logging.
  - SessionStart hooks were documented but never run; they now run.
  - Piped stdin waits 3 s for its first byte and says so if nothing arrives.
  - Redirected output keeps the console's encoding (what PowerShell decodes with), and JSON output is ASCII.
  - A summary request no longer ends in user → system → user.
  - SQLite UNC paths work.
  - The OpenAI-compatible provider handles a 413 and SSE labelled as JSON.
  - A malformed `.mcp.json` entry is skipped.

**Round 1, shell, file tools and permissions**

- **High**: the classifier still auto-approved code execution and secret reads. Examples:
  - `${_@P}`, `${!_}` and `test -v a[$(…)]`;
  - a repository-shipped `tools/cat`, and `pytest -h`;
  - option abbreviations such as `sort --compress-prog=sh` and `sed --in`;
  - value-taking options: `sed -l 5 'e …'`;
  - `git --no-index` and `git -C`, and an embedded bare repository whose config ran `core.sshCommand`;
  - `cat < .env` and `rg -g '*'`/`-uu`;
  - bash bracket globs such as `.[^x]nv`;
  - `date -fFILE`, `du --files0=FILE` and `find -files0-from`;
  - `cd x; cat ../y` after a failed `cd`.

  This led to the allowlist rewrite (H2 above). The bash tool also sets `safe.bareRepository=explicit`.
- **High**: allow rules prefix-matched commands too complex to split (`npm test && evil #$(` matched
  `bash(npm test:*)`). Such commands now match only pattern-less rules, and deny rules are checked against
  every command start, parentheses and braces included.
- **High**: the `grep` tool's own glob overrode its secret exclusions (ripgrep: the later glob wins). The
  exclusions now come last, are case-insensitive (`--iglob`), and exclude `.rein/` too.
- **Medium**:
  - cp932 has duplicate codes, so re-encoding an edited file rewrote untouched bytes; such files are now
    edited by splicing bytes.
  - Process groups survived the shell.
  - The Python grep fallback followed symlinks out of the project.
- **Low**:
  - New files were created with mode 0600.
  - UTF-16 BE files were rewritten as LE.
  - `rg`, `git` and `taskkill` were found through a lookup that tries the current directory (the project)
    first on Windows; it now uses absolute PATH entries only.
  - Hook output on Windows was decoded as UTF-8 only.
  - Git Bash's `/c/...` paths caused false prompts.
  - `suggest_rule` offered standing rules for interpreters such as `bash(python:*)`.

**Found while verifying round 1: project trust (High).** A cloned repository's own `.rein/config.toml`,
`permissions.local.json`, `.mcp.json` and `.env` took effect with no prompt at all. They can turn on bypass
mode, start programs, or send the API key elsewhere through `base_url` / `ANTHROPIC_BASE_URL`. They now
apply only in projects the user trusts (`rein/trust.py`): the terminal UI asks once, and `rein trust`
records it for headless runs.

**Round 2, shell classifier and trust gate.** The reviewer ran each probe through the permission engine in
plan mode and then executed it. All of the following were auto-approved, and every one reproduced:

- **High**: shlex is not bash, so commands split differently from how bash runs them:
  - a function definition, `ls () ( touch X ); ls`;
  - a comment followed by newlines, `echo #'⏎touch X⏎#'`;
  - a carriage return, as in `sort -t<CR> .env`.

  Deny rules didn't stop these either, because an ALLOW verdict was checked against its own subjects only.
- **High**: expansion checks ran after quote removal. `cat $'.env'`, `jq -n $'\x65nv'` and nested braces
  (`cat {.e,{x}}nv`, `sed p {--expression=e\ …,{x}}`) ran code or printed secrets.
- **High**: wildcard injection. A repository file named `--expression=e touch X` reached `sed -n p *` as an
  option.
- **High**: with `-f FILE`, the first operand was taken for the pattern and never vetted:
  - `grep -f README.md .env`;
  - `rg -f … .env …`;
  - jq's `-f` is a flag in jq 1.7, so `jq -f prog.jq data` ran a program the repository shipped.
- **High**: `cd` escapes:
  - a redirection in front of `cd` hid it (`>/dev/null cd /; head etc/passwd`);
  - `cd a/../../x` through an in-repo symlink is inside the workspace physically but outside logically;
  - `CDPATH` can send a relative `cd` anywhere.
- **High**: `git grep --untracked --no-exclude-standard` printed `.env`.
- **Medium**:
  - `git blame --ignore-revs-file FILE` (and `-S`) echoes the first line of any file;
  - `git branch --edit-desc` and `-u` write `.git/config`;
  - `git config edit` opens an editor (git 2.46+);
  - on Windows, globs were expanded on the Git Bash spelling of a path (`/c/…/.e*` matched nothing, so it
    passed).
- **Low**:
  - `&>1` writes a file named `1`;
  - a digit word before a redirection was dropped unvetted;
  - `~` follows `HOME` in Git Bash but `USERPROFILE` in Python;
  - an untrusted project's `.rein/commands/x.md` replaced the user's own `/x`;
  - a shipped `.rein/knowledge.db` was opened without trust;
  - "don't ask again" in an untrusted project was written where it would be ignored as untrusted next time.

Fixes:

- Decisions are now made on `shell_policy.lex`, a strict lexer for a small, unambiguous subset of bash.
  Everything outside it is opaque and always asks.
- Deny rules apply to read-only verdicts too.
- `-e`/`-f` make every operand a file, and jq `-f` is refused.
- Glob matches that start with `-` ask, and `*` skips dotfiles as bash's does, which also removes the false
  prompt for `wc -l *` next to a `.env`.
- `cd` must stay inside the workspace both logically and physically. A redirection in front of it makes the
  command opaque, and with `CDPATH` set a relative target asks.
- git: `--untracked`, `--no-exclude-standard`, `--ignore-revs-file` and `--file` (abbreviations included),
  `grep -O/-f` and `blame -S` are refused. `git config` always asks. `branch` and `tag` accept listing forms
  only.
- On Windows, paths are converted to native form before globbing, and `~` follows `HOME`.
- In untrusted projects:
  - user commands win over project commands of the same name;
  - the knowledge index needs trust;
  - grants last for the session only.
- `echo $?` no longer asks.

The reviewer's script re-runs every probe: all are now refused in plan mode and ask in default mode, and
deny rules fire on them. 46 of the 63 new tests fail on the code before this round. The other 17 guard
forms that must keep working, or keep asking.

**Found while verifying round 2: a repository's own git configuration (High).** `git clone` never copies
`.git/config` or hooks, but a project directory that arrives as an archive or a shared folder can carry
them. The classifier auto-approved `git status`, `git diff` and `git log`, and each of these was confirmed
to run a program with git 2.43:

- `core.fsmonitor`;
- a filter (`clean`) or `textconv` driver;
- a `post-index-change` hook, which runs whenever `git status` refreshes the index.

Separately, `blame.ignoreRevsFile` echoed a file from outside the repository, and `git status` recurses
into submodules with *their* configuration.

Read-only git commands are now auto-approved only after `tools/gitcheck.py` has read the configuration git
would use: the repository's, its worktree config, and every checked-out submodule's, found through the
index's gitlink entries (index versions 2–4). The check is conservative:

- anything that runs a program counts as unsafe, except Git LFS's standard filter;
- so do includes, and a work tree outside the project;
- anything the parser can't read the way git does counts as unsafe; the command then asks.

The parser follows git's grammar. Values are checked in both readings git versions use: git 2.43 turns
whitespace inside a value into spaces, newer versions keep it, and that changes where `core.hooksPath`
points.
It agreed with `git config --list` on 18,000 random configs and on 600 configs written by git itself.

**Round 3, shell classifier (D).** Each of these was auto-approved in plan mode and confirmed by running it:

- **Critical**: `git diff /dev/null .env` printed `.env`. Outside a repository, or with a path outside the
  work tree, `git diff A B` compares the plain files (an implicit `--no-index`), so any file could be
  printed. Every word of a `git diff` is now vetted like a file `cat` would read.
- **Critical**: `$PWD` and `$OLDPWD` counted as harmless, but bash splits an unquoted expansion into words.
  In a directory named `w -Osh -e X`, `git grep -e $PWD` passed `-Osh` and ran a program, past deny rules.
  The same trick let `grep … --label=$PWD` search the parent directory and `jq --arg v $PWD .` print the
  environment. The lexer now accepts no `$NAME` at all; only `$?` (digits) remains. A quoted `'$x'` is
  literal and judged as written, so `jq '$x'` and `sed '$d'` no longer ask, and jq's `$ENV` is refused by
  name.
- **High**: `cd / <README.md; head etc/passwd` was read-only, but a `cd` with a redirection wasn't followed.
  Such a `cd` now asks.
- **Medium**: `ps -auxe` printed every process's environment; procps reads `-aux…` as BSD options when no
  user `x…` exists. `ps` now accepts only listed option forms, never BSD `e`, and on macOS and the BSDs not
  `-e` either (it prints environments there).
- **Defence in depth**: a repository's `core.pager` and `pager.<cmd>` (other than true/false) make git
  commands ask.

**Round 3, everything since the baseline (E):**

- **High**: building the system prompt ran `git status` in every project, so a repository's
  `core.fsmonitor` ran at startup, before any prompt, in plan mode and for every sub-agent. The git line
  is now computed once, off the event loop, only where `gitcheck.repository_ok` passes, and without
  optional index writes.
- **High on macOS**: the "bash" tool ran `$SHELL` when it was zsh. zsh's `**/` recurses and `=cmd`
  expands, so `cat **/*` read files the classifier never vetted. The tool now always runs bash. A
  configured non-bash shell is still used, but then every command asks.
- **Medium**: a project's `.rein/commands/x.md` could attach `@../../.ssh/id_rsa` to the prompt. A
  project template's @mentions now attach only what `read_file` could read without asking. Separately,
  `@~/x` didn't expand.
- **Medium-low**: when a byte cut split a UTF-8 character, a legacy code page "fit" the whole piece. This
  garbled the head of long command output, `read_text(limit)` and so `read_file` over 16 MB. UTF-8 is now
  tried at every cut first, and the head and tail of output share one codec.
- **Low-medium**: a second Ctrl+C during the 2 s kill grace period left the process group running. The
  kill sequence is now shielded, and a second interrupt sends SIGKILL at once.
- **Low**:
  - a FIFO in the project froze the event loop; `read_file`, edits, `@file`, grep and the indexer now refuse
    non-regular files;
  - a `.rein` that can't be written killed long-output commands mid-run; the full log is now optional;
  - `rein keys set/unset` broke on UTF-16 or BOM `.env` files and now keep the file's encoding;
  - an interrupt quoted text that was already stored complete;
  - summary shrinking now also clips large tool inputs, such as `write_file` contents.
- **Windows, by reading** (confirmed in the SDK and CPython sources; not run):
  - The MCP SDK and cmd.exe look for programs in the current directory, the project, before PATH. MCP
    commands are now resolved through absolute PATH entries, and hooks get
    `NoDefaultCurrentDirectoryInExePath`.
  - Win32 opens `.mcp.json.` and `.env ` as `.mcp.json` and `.env`. Secret and protected names now cover
    trailing dots, spaces and `::$DATA` streams.
  - Git Bash parses its command line by Cygwin's rules, which turn `\\` into `\`, so the script now reaches
    it through a file.
  - Read-only files are refused rather than half-replaced.
  - ripgrep resolving to a `.cmd`/`.bat` shim isn't used, because cmd.exe would parse the search pattern.
- `rein doctor` now reports the shell and the project's trust state.
- `test_h1_decode_helpers` no longer depends on the machine's locale. The suite passes with cp932 forced
  for every test.

Both reviewers' scripts re-run every finding: all now ask in default mode and are refused in plan mode, or
no longer happen. 39 of the 56 new tests fail on the code before this round. The other 17 guard forms that
must keep working, or keep asking. One reviewer hypothesis didn't hold up: `printf -v` could reassign PATH
or CDPATH, but printf takes no options at all.

**Round 4.** Both reviewers confirmed every round-3 fix with their scripts, and neither agreed yet.

The classifier reviewer showed that the git check was still a denylist with gaps. With git 2.43, each of
these made `git status` run a program, and, because the system prompt ran `git status`, so did merely
starting rein:

- a partial clone's lazy fetch through `core.sshCommand` or `remote.*.uploadpack`;
- a SHA-256 repository, whose index entries the parser read at SHA-1 offsets, so submodules went unseen;
- a `core.worktree` that shifts where submodules and hooks are;
- an empty `sub/.git`, which git passes over in favour of the parent repository;
- `core.hooksPath = %(prefix)/…`.

Classifier bypasses:

- `ps -u -axwwe`: a failed SysV value makes procps parse everything again as BSD options, `e` included;
- `git diff . src`: outside a repository, directories are compared file by file;
- `git show HEAD:.env` and `git blame .env` printed a committed secret;
- `cd a/../x` followed the physical path, while bash follows the logical one;
- a deleted working directory was judged where bash no longer runs.

Fixes:

- The system prompt's git line no longer runs git: the branch is read from `HEAD`. Nothing runs at
  startup, whatever the repository says.
- `gitcheck` is now an allowlist of keys known to be inert. Everything else asks, including partial clones,
  `core.sshCommand`, `credential.*`, `url.*`, unknown sections and `core.editor`.
- Repository discovery mirrors git's `is_git_directory`. Index entries are parsed with the object id
  length the repository declares. A submodule's `core.worktree` must be its own checkout.
- `ps` accepts only forms that parse the same way in both modes: flag clusters, pid lists and formats.
- git words that name a secret, including the path half of `REV:path` and pathspec magic, ask, and so
  does a `git diff` with two paths when one of them is a directory.
- `cd` is followed logically as well as physically, and the classifier judges from the directory `run()`
  will use.
- jq's `ENV` is refused in any spelling.
- `harden_env` adds `grep.fallbackToNoIndex=false`.

The regression reviewer found four problems:

- a FIFO at `.git/index` hung startup; every file gitcheck reads is now opened only if it is regular;
- a `bash` on PATH inside the project was used (shell lookups now skip the workspace, which the agent
  itself can rewrite);
- MCP servers in an activated project virtualenv no longer started (MCP commands now follow PATH as the
  user set it, minus the current directory and relative entries);
- a FIFO named `*.pdf` blocked the indexer.

Its smaller points:

- `core.fsmonitor=true`, git's own daemon and Scalar's default, is now accepted;
- a write that will be refused no longer asks for approval first;
- the remaining plain `open()` calls go through `textio.open_regular`.

**Round 5.** Both reviewers confirmed every round-4 fix, and the regression reviewer found no security
issue in it.

The classifier reviewer found five ways around it:

- **High**:
  - `ps -eHT`: procps refuses a thread view combined with a hierarchy view, and parses everything again
    as BSD options, `e` included;
  - a `.git` pointing outside the workspace (a `gitdir:` file, a symlink, a `commondir`) let
    `git show` print another repository's files;
- **Medium-high**: `.git/HEAD` text went verbatim into the system prompt, where it could close the
  environment block;
- **Medium**:
  - `format.pretty = %G?` made `git log` verify signatures with gpg;
  - a committed `.env` was printed by `git show HEAD`, `git grep` and `git log -p`, while `cat .env`
    asks.

Fixes:

- `ps` drops the thread and hierarchy views. 17,000 combinations of what remains, mixed SysV and BSD
  forms included, leak nothing on procps-ng 4.0.4.
- A git or common directory outside the workspace asks. The exceptions are layouts that git's own
  back-reference proves genuine: a linked worktree's `<gitdir>/gitdir`, and a submodule's
  `core.worktree`.
- HEAD yields only a well-formed ref name, and the prompt escapes control characters in the paths it
  shows.
- Signature formats (`%G`, `%(signature`) and `--show-signature` ask, and so does `format.pretty`
  containing `%G`.
- In a repository whose index tracks a secret-named file, the subcommands that print contents ask.
- The `git diff` directory test now sees Git Bash's path spelling.

The regression reviewer showed that the round-4 allowlist rejected ordinary repositories: a submodule
checkout, a CI checkout, `scalar register`, gh's `remote.*.gh-resolved`, git-flow, git-town and git-svn
settings, a per-repository `core.sshCommand`, and an in-repository `blame.ignoreRevsFile`. Network-only
settings are inert while nothing fetches, and the auto-approved commands can't fetch, since every
partial-clone trigger is refused. Such commands now also run with `GIT_NO_LAZY_FETCH=1`, which git ≥ 2.44
honours. On that basis these settings, server-side settings, `commitGraph.*` and other tools' namespaces
are accepted. So is `core.worktree` wherever it names the work tree being checked, and an
ignore-revs file inside the work tree that isn't a secret. All 17 of the reviewer's ordinary
repositories pass; a partial clone still asks.

**CI on Windows and macOS.** The suite now runs on GitHub Actions on Linux (3.11, 3.13), Windows (3.11,
3.13) and macOS (3.13). The first runs found:

- tool output spelled paths with backslashes on Windows; every tool now writes forward slashes, which
  Git Bash, Python and Windows all accept;
- `http.<url>.extraheader`, which `actions/checkout` writes, made every git command ask;
- tests that assumed POSIX: executables without a PATHEXT extension, `HOME` for `Path.home()`, TOML
  strings with `C:\` paths, cp1252-unencodable test data, tab characters in file names, POSIX
  permission bits;
- tests that assumed ripgrep and a UTF-8 locale.

macOS passed once the round-3 zsh and BSD `ps` fixes were in.

**Round 6.** Both reviewers confirmed every round-5 fix: the classifier reviewer's 17 round-5 checks
and rounds 3 and 4 stay refused, and the regression reviewer's 17 ordinary repositories pass. Following
the owner's direction, the High and Medium findings were fixed and the low ones left, except where the
fix was one line.

The classifier reviewer (D) found:

- **High**:
  - `git cat-file --filters` runs smudge filters. With Git LFS, which most users install globally, that
    contacts the LFS server a cloned repository's `.lfsconfig` names, and with a crafted `.git` it runs
    `credential.helper` or `core.sshCommand`;
  - an unpopulated submodule's repository (`.git/modules/<name>`) was never checked, yet
    `diff.submodule=diff` makes `git show` run `git diff` inside it, with its own textconv driver;
  - `ps -efoargs:999 -p1 --deselect` and `ps --pid=N -efOargs` still fell back to BSD parsing, where
    `e` prints environments;
- **Medium**:
  - a `.git` inside the workspace whose `objects` and `refs` are symlinks into another repository let
    `git show HEAD:notes.txt` print that one's files;
  - the tracked-secret scan missed split indexes, sparse indexes and index v4's prefix compression.

The regression reviewer (E) found:

- **Medium**: the tracked-secret rule was too broad. In repositories that commit `.env.production`,
  `.npmrc`, a debug keystore or test certificates on purpose, `git log --oneline`, `git diff --name-only`
  and `git blame FILE` asked, though they print no unnamed file's contents;
- **Medium-low**: the scan called `looks_secret` on every entry of a large index: 3.8 s for 300,000
  entries, on the event loop, after every index change;
- **Low-medium**: a session rooted below the repository's top level asks for every git command (not
  changed; see below).

Fixes:

- `--filters` asks. Every auto-approved command also runs offline: `GIT_LFS_SKIP_SMUDGE=1`,
  `protocol.allow=never`, an empty `credential.helper` (which clears the helper list),
  `GIT_TERMINAL_PROMPT=0` and `GIT_NO_LAZY_FETCH=1`. The network-only settings stay inert on that basis:
  Git LFS's clean filter, which `git status` and `git diff` run, was checked to run neither helper. It
  does reinstall LFS's own standard hooks.
- Every repository under `<common>/modules` is checked like a checked-out submodule, at any depth (names
  may contain slashes), and its `core.worktree` must lie in the superproject.
- `e` (every process) never goes with a pid list, `--deselect` or a BSD word. What remains leaks nothing
  on procps-ng 4.0.4: 23,000 flag-cluster lists with `e`, 20,000 more with formats and sort keys added.
  `ps -ef`, `ps -eF` and `ps -eo pid,args` still run.
- No symlink among what git reads a repository from (HEAD, objects, packs, refs, the index) may lead out
  of the workspace. Shared hook folders are fine.
- One cached pass over each index serves both checks: the submodules, and whether a secret may be
  tracked. It reads every shared index too, and counts a sparse-directory entry as a possible secret. It
  locates a single hint pattern in the raw bytes and decodes only the entries it falls in; version 4 is
  walked in full. 300,000 entries take 0.36 s instead of 3.8 s.
- With a tracked secret, only commands that can print the contents of files their words don't name ask:
  - `grep` and `cat-file`;
  - `show`, `diff` and `stash show`, unless they print names or counts only;
  - `log` and `whatchanged` with a patch option (prefixes count; pickaxe `-S`/`-G` too);
  - `show` with an object id, which prints a blob whatever the format.

  Commands limited to named files (`git log -p -- app.py`, `git show HEAD:app.py`) and `blame` don't ask.
- One-line fixes:
  - branch names with `<` or `>` stay out of the system prompt;
  - the prompt escapes only control characters and line separators, so a full-width space (U+3000) in a
    path stays as it is;
  - `fsmonitor.*` is no longer inert.

**Round 7.** Both reviewers confirmed every round-6 fix. D's scripts show rounds 3 to 6 all refused. E
checked 24 real indexes (SHA-1 and SHA-256; versions 2 to 4; split; extended flags) against
`git ls-files --stage` and found no difference. E's 17 ordinary repositories pass, and so do the six
repositories that commit secret-named files on purpose.

Findings:

- **High (D)**: a `.git` whose detached HEAD was an object id in upper case is a repository to git but
  wasn't to rein. rein passed it over, found no repository, never read its config, and an auto-approved
  `git status` ran its `core.fsmonitor` program. The reverse also broke: rein accepted some HEADs that
  git rejects (`ref:` followed by `\v`). Git then passes over the directory and uses a parent's
  configuration, which rein never checked.
- **Medium (D, E)**: a tracked `.env` was still printed without approval by:
  - `git reflog -p` and `git status -v`;
  - `git show :0:.env` and `git show 'HEAD@{<date> <time>}:.env'`: the name was vetted only after the
    first colon;
  - `git diff HEAD:src HEAD:`: two trees, which `diff` prints in full;
  - `--full-diff` with named paths.

Fixes:

- Repository recognition mirrors git's `is_git_directory` exactly:
  - hex of either case;
  - only space, tab, CR and LF after `ref:`;
  - `access(X_OK)` for objects and refs;
  - only trailing CR and LF trimmed from `commondir`.

  A `.git` that looks like a repository but fails the test now asks instead of being passed over.
- `reflog` is judged like `log`, and `status` with `-v` like `diff`.
- Every text after a colon in a word is vetted as a path.
- `REV:path` counts as naming a file only for `show`.
- `--full-diff` disables the named-files shortcut.
- `GIT_ALLOW_PROTOCOL` is now set empty for auto-approved commands. It overrides a repository's
  `protocol.<name>.allow`, which `protocol.allow=never` alone didn't (D, Low).

Left as Low, per the owner's rule:

- with over 20,000 loose refs, the symlink check gives up and git commands ask;
- a symlinked `logs/` can show another repository's commit subjects through `git reflog`;
- `git stash show` and `git log -S` without `-p` ask in a repository that tracks a secret, though
  they print no file contents;
- a sparse-index repository always counts as tracking a secret.

Not changed, by design or as a known limitation:

- The Python grep fallback checks its stop flag between files. A catastrophically backtracking regex on
  one line can't be interrupted, because Python's `re` doesn't support it; ripgrep is unaffected.

- Anthropic feature switches are still per process rather than per model (only the structured-output case,
  M13, is narrowed). A gateway that rejects a beta for every model would otherwise need one failed request
  per model; the trade-off is documented here instead of adding per-model state.
- The memory extractor advances its cursor before the extraction runs, so two overlapping runs never
  process the same turns. A failed run skips its turns instead of retrying them.
- The shell classifier remains a convenience, not a sandbox (see the README's limitations).
- Searching a directory from the shell (`rg PAT dir`, `grep -r`) asks, because it would read every file below
  it, `.env` included. The `grep` tool does the same search with secret exclusions, and the bash tool's
  description and the plan-mode refusal point to it.
- `echo $HOME` and other unquoted variables ask (see round 3); only `$?` is accepted.
- A secret that only history holds (committed, then deleted) can still be printed by `git log -p`:
  only the index is checked for secret-named files. A secret that is still tracked makes the git
  commands that can print unnamed files' contents ask.
- A session rooted below its repository's top level (a monorepo package with its own `.rein/`) asks for
  every git command, because the git directory lies outside the workspace (round 6, E). It asks rather
  than misjudging; start rein at the repository's root to have git commands auto-approved. A symlinked
  `.git` directory asks for the same reason.
- `ps -e` together with a pid list asks; `ps -A -p N` is the same selection and runs.
- On Windows with Python 3.11, the test run prints "Event loop is closed" at teardown. This is
  CPython's own warning about subprocess pipes collected after a test's event loop closed; 3.12+ doesn't
  print it.
- On Windows, hook commands don't find programs in the project directory by a bare name
  (`NoDefaultCurrentDirectoryInExePath`); name them with a path (`.\guard.bat`).
- The system prompt says which branch is checked out, but not how many files are modified; the model runs
  `git status` when it needs that.
- On Windows, commands get `PYTHONIOENCODING=utf-8` unless it is set. Python programs then print UTF-8
  that rein decodes consistently, instead of failing on characters outside the ANSI code page. A Python
  script that redirects its own output to a file writes UTF-8 too. Set the variable yourself to change
  this.
- `rein -p` waits up to 3 s for piped input whenever stdin isn't a terminal, which includes Git Bash's
  mintty terminal. `< /dev/null` skips the wait; the message says so.
- Process output falls back to the locale's code page before the OEM one, so on Western Windows cp1252
  usually wins over cp437/cp850 for console programs.

## Verification

- `pytest` passes: 665 tests (240 before) on Python 3.13 and 3.11 with the owner's pinned versions, and
  with cp932 forced as the locale. `ruff check`, `ruff format --check` and `mypy` (59 source files) are
  clean.
- Windows-only code paths (Git Bash discovery, `taskkill`, `pwd -W`, the stdin thread) can't run in this
  Linux build environment. Where possible their logic is covered by tests that simulate Windows (Git Bash
  discovery with a fake install, the stdin reader on a pipe, the cp932 locale). Run `rein doctor` and one
  short session with a tool call on the Windows machine before relying on them.
