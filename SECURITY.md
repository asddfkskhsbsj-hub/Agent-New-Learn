# Security

rein is a coding and operations agent for one person on their own machine. This page says what it
protects, how, and what it does not protect against. Read it before pointing rein at a repository you
did not write, at production systems, or at data you must not send to a model provider.

## Reporting a vulnerability

Please report security problems privately through GitHub's **Report a vulnerability** (the Security tab
of this repository), not in a public issue. Include what you ran, what happened and what you expected; a
command line or a small repository that reproduces it helps most.

## The boundary

Commands the agent runs (the bash tool, and `run_checks` through it) run in an **operating-system sandbox**
where the machine has one: bubblewrap on Linux, `sandbox-exec` on macOS (`shell.sandbox = "auto"`, the
default). A command auto-approved as read-only can write nothing but the temporary folder, can't reach the
network, and can't see credential files (`~/.ssh`, `~/.aws`, `~/.config/gh`, `~/.netrc`, ... and rein's
own home); so if the read-only classifier misjudges a command, the command still can't do anything. A
command you approved can write only inside the project, its `additional_dirs`, the temporary folder and
the package caches (`shell.sandbox_writable`); it reaches the network and your credentials (a `git push`
needs your key), never rein's own keys file. On Linux a command sees the machine's processes (`ps` and
`lsof` are how a host is diagnosed) but not the environment or memory of rein and the shells it was started
from, where API keys you exported live; under "strict" it sees no other process at all. `shell.sandbox = "strict"`
refuses to run a command without a sandbox and hides your credentials from approved commands too. A
project's own config can make the sandbox stricter, never weaker. `rein doctor` and the web UI's
Environment say which sandbox is in use.

Everything else runs as you, with your privileges: hooks and MCP servers (programs you configured), the ops
pack's fixed read-only probes (which need your cluster credentials), and any command on Windows, which has
no sandbox. What rein adds there is a policy in front: it decides which actions need your approval, keeps
keys and configured secrets away from what it runs and from the model, and records what happened. Run it
in a container or VM for untrusted code, unattended runs, or anything shared.

## What runs without asking

Anything with side effects asks first, unless a rule you wrote or a permission mode you chose allows it.
The exception is the bash tool's **read-only classifier** (`tools/shell_policy.py`): a command it can
prove read-only runs without a prompt, also in plan mode and in sub-agents. It reads commands with a strict
lexer that accepts only an unambiguous subset of bash, and allows a program only from an allowlist that
lists, per program, the exact options that can't run programs, write files or read files other than the
ones named; file arguments are vetted like `read_file` paths, and any expansion it can't evaluate means
"ask". git commands also need the repository's own configuration to be provably inert (an allowlist of
settings) and its git directory inside the workspace, and they run with transports, lazy fetches, LFS
downloads and credential prompts turned off; in a repository that tracks a secret-named file, git commands
that could print files they don't name ask. A file that was committed and later removed from the index is
no longer known to be there, so `git log -p` can still print it. `tests/test_shell_policy.py` holds the
commands that must ask and those that must keep running; a classifier change has to keep both tables green.

The classifier only decides which prompts to skip. It is not a security boundary: an approved command can
do anything you can.

**Permission modes.** `default` asks before side effects. `accept-edits` applies file edits inside the
project without asking, except edits to `.git/`, `.rein/` and `.mcp.json`, which can make programs run
later. `plan` allows read-only tools only. `bypass` asks for nothing, though deny rules still apply; it does
not belong on a production host.

## Keys and secrets

- API keys are read from the environment, then `<project>/.env` (in a trusted project only), then
  `~/.rein/.env`. Values from `.env` files go to the provider clients directly and are never exported to
  rein's environment, so they never reach commands the agent runs. `rein keys set` writes
  `~/.rein/.env` owner-only (mode 0600; on Windows a protected DACL for you and SYSTEM).
- Files that look like secrets (`.env*`, keys, `credentials.json`, ...) ask before they are read, and the
  web UI lists them without ever showing or attaching them.
- rein's log redacts keys; `rein keys` and the startup banner warn when a `.env` is readable by others or
  not git-ignored.

What a child process inherits from rein's environment:

| Child | Environment |
|---|---|
| `bash`, command auto-approved as read-only | yours, minus provider keys, minus every credential-like name (`*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*API_KEY*`, `*ACCESS_KEY*`, `*PRIVATE_KEY*`, `*CREDENTIAL*`, `SSH_AUTH_SOCK`, `KUBECONFIG`, ...), minus `shell.scrub_env_extra` |
| `bash`, command you approved (or a rule allowed) | yours, minus provider keys (`shell.scrub_env`) and `shell.scrub_env_extra`: other credentials stay, since `gh` or `aws` may need them |
| hooks | yours, minus provider keys and `shell.scrub_env_extra` |
| stdio MCP servers | the MCP SDK's short list (`HOME`, `PATH`, `SHELL`, `USER`, ...; on Windows `APPDATA`, `USERPROFILE`, ...) plus the server's own `env` table |

This is environment hygiene, not isolation: a credential in a variable named `FOO` passes. Add such names
to `shell.scrub_env_extra` (fnmatch patterns such as `"AWS_*"`).

## Repositories you just cloned

A repository can ship files that change what rein does by itself: `.rein/config.toml` (hooks, permission
rules, provider endpoints), `.rein/permissions.local.json`, `.mcp.json` (servers started at launch), `.env`
(`REIN_*` settings, `ANTHROPIC_BASE_URL`), `.rein/packs/` (domain packs), `.rein/runbooks/` and
`.rein/knowledge.db`. These take effect only once you **trust** the project: the first interactive start
asks, `rein trust` records it for headless runs, `rein trust --remove` withdraws it. Trust pins the
contents of the configuration files, so after a `git pull` that changes one of them (a new MCP server, a
hook) the project counts as untrusted again. Until then rein says which files it ignores, and "don't ask
again" lasts for the session only. `AGENTS.md` and `.rein/commands/` are read regardless: they are text
for the model, not settings, and a project command never replaces one of yours with the same name.

## The web UI

`rein web` listens on 127.0.0.1 only. It prints a link with a per-run token in its fragment (never sent
over the network); the page keeps the token for that port and sends it with every request, and every
request must also name this server as its Host (against DNS rebinding) and its Origin (against other
sites). Writes are JSON-only POSTs; trusting a project needs an explicit confirmation. The page builds its
DOM from text (no `innerHTML`) under a Content-Security-Policy that allows only its own scripts and styles.
Treat the link like a password; restarting rein revokes it. A browser rein starts itself (`rein web`,
`--app`, rein-desktop) gets a one-time launch code instead, which the page trades for the token within a
minute: every user of a machine can read a program's command line, so the token never appears on one.

The reconciliation workspace's writes (a match by hand, a disposition, a sign-off, reopening) are a person's:
the model has no tool that makes them. Each one is checked against the saved report (only unmatched rows of
that report, only a report file inside the project's `.rein/reconciliations`, no link followed), redacted like
anything rein saves, recorded in the audit trail as yours, and refused on a signed-off report until it is
reopened. What the workspace sends with a prompt is a reference to a report and rows; the text the model gets
is built by the server from the saved (already redacted) report.

## Domain packs: redaction and the audit trail

A pack (`ops`, `software`, `data`, `finance`, `healthcare` or your own) can redact values before they reach
the model: tool results, what the UI shows of them, the audit trail, bash's saved output and `@`
attachments. Values are found by pattern (with a checksum where one exists) and, for tables, by column
header. The built-in packs except `software` also withhold images and PDFs, which text patterns can't check. Redaction is pattern matching: it
lowers what leaves the machine and is not a guarantee. Values it doesn't recognize get through, and the
packs do not make rein compliant with PCI DSS, HIPAA or anything else. Regular expressions from a pack
(and the model's `log_search` pattern) are checked before they run, and a search with the model's pattern
runs in a separate process that is killed at a deadline.

A pack with `models = "local"` (`healthcare`) keeps its text on this machine, because no pattern finds a
name that nothing marks as one ("Jane was admitted"). rein refuses to start it with a model, embedding
service or reranker whose URL isn't this machine (a loopback address or `localhost`), and the router checks
every request again, so a model switch, a sub-agent or background work can't reach a remote provider either.
A private-network address or any other host name counts as remote: it says nothing about whose machine it is.
Only your own `~/.rein/config.toml` widens this, for one pack: `local_hosts` names servers on your network
you trust with the data, `allow_remote = true` allows any provider; a project's config that sets `[packs]` is refused, so a repository can't
send its own notes to a provider. Its free-text redaction (labelled names, dates, street addresses, ZIP
codes, ages over 89) is a second layer, not the one this rests on. An MCP server reached by URL that isn't
local is not started for such a pack. Any other MCP server is a program rein can't see into, so each of its
calls asks you, showing the input it would send: the server's `trust`, allow rules and earlier grants,
bypass and accept-edits modes and a hook's approval don't skip that prompt, and it offers no "always
allow". Hooks you configure receive tool inputs, as always: they are your own code.

The `finance` pack's `reconcile` reads two files under `read_file`'s rules and saves its report, redacted,
in `.rein/reconciliations/`, which keeps a `.gitignore` of its own so the transaction rows in it are never
committed by accident. Matches you make by hand in the web UI are recorded there too (`decisions.jsonl`,
your reason redacted like anything rein saves) and in the audit trail; rows are identified by a hash keyed
with a per-project `.key` in that folder, so a row holding a card number can't be checked against guesses.
Only the browser endpoint records a decision; no tool does.

`run_checks` (the `software` and `data` packs) runs the project's own test, lint and build commands, which
execute the project's code: it is gated exactly like bash (bash's rules decide it, it asks otherwise, and
bash's hooks see it). `rein eval` runs a pack's scenario setup commands without asking, in a temporary
directory: scenarios are pack code, so only the built-in packs, your own and a trusted project's are run.

The audit trail records every tool call with how it was authorized and how it ended, its input redacted.
It is an operator's record written on a best-effort basis, not a tamper-proof log.

## Known gaps, and why they stay

| Gap | Why |
|---|---|
| The sandbox covers commands, not everything | Hooks, MCP servers and the ops probes run unsandboxed (they are programs you chose, or fixed read-only ones that need your credentials); Windows has no sandbox; an approved command can still change anything in the project and use the network. It limits a mistake's reach; it is not an isolation boundary for hostile code: use a container or VM for that, and don't run rein as a shared service. |
| Retrieved text can steer the model (prompt injection) | No deterministic fix keeps an agent useful. What limits the damage is approval for side effects, the trust gate and the environment scrub, not a provenance system. |
| MCP trust is per server | `"trust": true` is an opt-in you write; without it every MCP tool asks, and `mcp__server__tool` rules give finer control. A server's `readOnlyHint` only lets calls the model issued together run in parallel; it grants no permission. |
| No MCP OAuth client | Static headers (with `${VAR}` expansion) work for token-based servers; servers that need OAuth discovery or refresh are not supported. |
| Memory can learn what the conversation says | The extractor sees user and assistant prose and the start of tool calls, never tool results, with credentials masked. Every write is checked by structure (key formats, passwords stated in prose, random-looking tokens, the key values rein holds) and refused on a match, reads are masked, and memories can be listed and deleted. A credential in no recognizable shape, stated as a plain word, can still get in. |
| Remote embeddings and reranking | Embeddings go to Voyage only with `VOYAGE_API_KEY` and `rag.paths` configured (`rag.embeddings = "fastembed"` or `"none"` keeps them local); passages go to a reranker only when `rag.rerank` is set. What is sent has credentials removed and the pack's redaction applied; the rest of the passage text does leave the machine. |
| Single user | No accounts, tenants or spend ceiling: rein is not a service. |
