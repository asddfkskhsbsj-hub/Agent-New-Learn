# Security

Bosun is a coding and operations agent for one person on their own machine. This page says what it
protects, how, and what it does not protect against. Read it before pointing Bosun at a repository you
did not write, at production systems, or at data you must not send to a model provider.

## Reporting a vulnerability

Please report security problems privately through GitHub's **Report a vulnerability** (the Security tab
of this repository), not in a public issue. Include what you ran, what happened and what you expected; a
command line or a small repository that reproduces it helps most.

## The boundary

By default Bosun has **no operating-system sandbox**. Every command it runs, every hook and every MCP server
runs as you, with your privileges: whatever your account can read on disk (`~/.aws/credentials`, an SSH
key, `~/.config/gh/hosts.yml`), an approved command can read too. What Bosun adds is a policy in front of
that: it decides which actions need your approval, keeps keys and configured secrets away from what it runs
and from the model, and records what happened. Run it in a container or VM for untrusted code, unattended
runs, or anything shared.

**The optional sandbox.** With `[sandbox] mode = "on"` (or `"required"`) in `~/.bosun/config.toml`, or
`bosun --sandbox on`, the commands the agent runs (`bash` and `run_checks`) run in an OS sandbox:
bubblewrap on Linux, `sandbox-exec` on macOS. Approval still decides whether a command runs; the sandbox
limits what it reaches once it does. Inside it a command:

- writes only the project, `permissions.additional_dirs`, `sandbox.writable` and temporary files (on
  Linux a private, empty `/tmp` per command);
- can't change what makes Bosun or git run code: the git directory's hooks and configuration (submodules'
  too), `.bosun/`, `.mcp.json`, `.env` and `.envrc` stay read-only, and so do your home directory's
  dot-files if the project contains your home; the directories above them can't be renamed or removed,
  so none of them can be moved aside and replaced;
- can't read Bosun's home (API keys, sessions), the usual credential stores (`~/.ssh`, `~/.aws`,
  `~/.config/gcloud`, `~/.kube`, `~/.docker`, `~/.netrc`, `~/.npmrc`, ...) or what you list in
  `sandbox.hidden`;
- has no network unless `sandbox.network = true`, except to the hosts in `sandbox.allowed_hosts`,
  reached through a filtering proxy in Bosun (HTTP and HTTPS on ports 80 and 443 unless a port is named; a
  refused host is reported to the model). A host name that resolves to a loopback, private, link-local or
  other non-public address is refused, and the proxy connects to the address it checked; only an entry
  that is an IP address, or `localhost`, reaches a non-public address. Through an upstream proxy
  (`HTTPS_PROXY`), Bosun checks what it can resolve itself and the upstream's lookup and policy decide the
  rest; an upstream Bosun can't use (not `http://`) refuses the connection rather than going direct. A plain
  HTTP request carries a Host naming the allowed host and serves one request per connection; inside an
  HTTPS tunnel Bosun sees only the name asked for, so a CDN that still routes by the Host inside TLS
  (domain fronting) could reach another of its sites: list hosts you trust, not shared CDNs. On Linux it can't connect to the Unix sockets under `/run`
  (docker, D-Bus, your runtime directory) or see other processes.

`sandbox.auto_allow = true` lets commands that would ask run without asking, because the sandbox contains
them. It applies only with the network off (so what a command reads can't leave the machine, except to
the hosts you allowed: list registries, not hosts where anyone can store what is sent to them, such as
object storage or paste sites), never to a
command the classifier can't read or warns about, and never ahead of deny rules or plan mode; such a
command gets no credential-like variables, like a read-only one. Within the project it can change
anything, so keep your work in git. When a sandboxed command fails, the model is told it ran in the
sandbox and may ask to run it again with `outside_sandbox: true`, which always asks you; in `"required"`
mode that is refused, and no command runs if the sandbox isn't available.

What the sandbox doesn't cover: hooks, MCP servers, Bosun itself and your own `!` commands run as before.
The project stays writable, so a command can change files that run later when *you* run them (a
`Makefile`, `package.json` scripts, `.vscode/tasks.json`): review the diff before running them. On Linux
only paths that exist can be made read-only: a `.bosun/config.toml`, `.mcp.json` or `.env` a command creates
is caught by the trust pin instead (the project is untrusted until you confirm). Unix sockets outside
`/run`, and with the network on abstract sockets, stay reachable unless you hide them. The kernel is
shared. Windows has no sandbox.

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
project without asking, except edits to `.git/`, `.bosun/` and `.mcp.json`, which can make programs run
later. `plan` allows read-only tools only. `bypass` asks for nothing, though deny rules still apply; it does
not belong on a production host.

## Keys and secrets

- API keys are read from the environment, then `<project>/.env` (in a trusted project only), then
  `~/.bosun/.env`. Values from `.env` files go to the provider clients directly and are never exported to
  Bosun's environment, so they never reach commands the agent runs. `bosun keys set` writes
  `~/.bosun/.env` owner-only (mode 0600; on Windows a protected DACL for you and SYSTEM).
- Files that look like secrets (`.env*`, keys, `credentials.json`, ...) ask before they are read, and the
  web UI lists them without ever showing or attaching them.
- Bosun's log redacts keys; `bosun keys` and the startup banner warn when a `.env` is readable by others or
  not git-ignored.
- Bosun's own folder (`~/.bosun`, or `BOSUN_HOME`), with your transcripts, memory and the audit trail, is
  private to you on Linux and macOS (mode 700); one left open by an earlier version is closed at the next
  start. On Windows it relies on your profile folder's permissions.

What a child process inherits from Bosun's environment:

| Child | Environment |
|---|---|
| `bash`, command auto-approved as read-only | yours, minus provider keys, minus every credential-like name (`*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*API_KEY*`, `*ACCESS_KEY*`, `*PRIVATE_KEY*`, `*CREDENTIAL*`, `SSH_AUTH_SOCK`, `KUBECONFIG`, ...), minus `shell.scrub_env_extra` |
| `bash`, command you approved (or a rule allowed) | yours, minus provider keys (`shell.scrub_env`) and `shell.scrub_env_extra`: other credentials stay, since `gh` or `aws` may need them |
| hooks | yours, minus provider keys and `shell.scrub_env_extra` |
| stdio MCP servers | the MCP SDK's short list (`HOME`, `PATH`, `SHELL`, `USER`, ...; on Windows `APPDATA`, `USERPROFILE`, ...) plus the server's own `env` table |

This is environment hygiene, not isolation: a credential in a variable named `FOO` passes. Add such names
to `shell.scrub_env_extra` (fnmatch patterns such as `"AWS_*"`).

## Repositories you just cloned

A repository can ship files that change what Bosun does by itself: `.bosun/config.toml` (hooks, permission
rules, provider endpoints), `.bosun/permissions.local.json`, `.mcp.json` (servers started at launch), `.env`
(`BOSUN_*` settings, `ANTHROPIC_BASE_URL`), `.bosun/packs/` (domain packs), `.bosun/runbooks/` and
`.bosun/knowledge.db`. These take effect only once you **trust** the project: the first interactive start
asks, `bosun trust` records it for headless runs, `bosun trust --remove` withdraws it. Trust pins the
contents of the configuration files and of each project pack's `pack.toml` (its allow rules and
`log_dirs`), so after a `git pull` that changes one of them (a new MCP server, a hook, a pack's rules) the
project counts as untrusted again. Until then Bosun says which files it ignores, and "don't ask
again" lasts for the session only. `AGENTS.md` and `.bosun/commands/` are read regardless: they are text
for the model, not settings, and a project command never replaces one of yours with the same name.

## The web UI

`bosun web` listens on 127.0.0.1 only. It prints a link with a per-run token in its fragment (never sent
over the network); the page keeps the token for that port and sends it with every request, and every
request must also name this server as its Host (against DNS rebinding) and its Origin (against other
sites). Writes are JSON-only POSTs; trusting a project needs an explicit confirmation. The page builds its
DOM from text (no `innerHTML`) under a Content-Security-Policy that allows only its own scripts and styles.
Treat the link like a password; restarting Bosun revokes it.

## Redaction and the audit trail

Credentials in recognizable formats (private keys, AWS, GitHub, GitLab, Slack, OpenAI, Anthropic, Stripe,
Google, npm, Hugging Face and SendGrid tokens, JWTs, passwords in URLs, bearer tokens) are redacted from what
the model reads by default, with or without a pack (`redact_credentials = false` turns it off). A pack (`ops`,
`software`, `data`, `finance`, `healthcare` or your own) can redact more values before they reach the model: tool results, what the UI shows of them, the audit trail, bash's saved output and `@`
attachments. Values are found by pattern (with a checksum where one exists) and, for tables, by column
header. The built-in packs except `software` also withhold images and PDFs, which text patterns can't check. Redaction is pattern matching: it
lowers what leaves the machine and is not a guarantee. Values it doesn't recognize get through, and the
packs do not make Bosun compliant with PCI DSS, HIPAA or anything else. Regular expressions from a pack
(and the model's `log_search` pattern) are checked before they run, and a search with the model's pattern
runs in a separate process that is killed at a deadline.

A pack with `models = "local"` (`healthcare`) keeps its text on this machine, because no pattern finds a
name that nothing marks as one ("Jane was admitted"). Bosun refuses to start it with a model, embedding
service or reranker whose URL isn't this machine (a loopback address or `localhost`), and the router checks
every request again, so a model switch, a sub-agent or background work can't reach a remote provider either.
A private-network address or any other host name counts as remote: it says nothing about whose machine it is.
Only your own `~/.bosun/config.toml` widens this, for one pack: `local_hosts` names servers on your network
you trust with the data, `allow_remote = true` allows any provider; a project's config that sets `[packs]` is refused, so a repository can't
send its own notes to a provider. Its free-text redaction (labelled names, dates, street addresses, ZIP
codes, ages over 89) is a second layer, not the one this rests on. An MCP server reached by URL that isn't
local is not started for such a pack. Any other MCP server is a program Bosun can't see into, so each of its
calls asks you, showing the input it would send: the server's `trust`, allow rules and earlier grants,
bypass and accept-edits modes and a hook's approval don't skip that prompt, and it offers no "always
allow". Hooks you configure receive tool inputs, as always: they are your own code.

The `finance` pack's `reconcile` reads two files under `read_file`'s rules and saves its report, redacted,
in `.bosun/reconciliations/`, which keeps a `.gitignore` of its own so the transaction rows in it are never
committed by accident. Matches you make by hand in the web UI are recorded there too (`decisions.jsonl`,
your reason redacted like anything Bosun saves) and in the audit trail; rows are identified by a hash keyed
with a per-project `.key` in that folder, so a row holding a card number can't be checked against guesses.
Only the browser endpoint records a decision; no tool does.

`run_checks` (the `software` and `data` packs) runs the project's own test, lint and build commands, which
execute the project's code: it is gated exactly like bash (bash's rules decide it, it asks otherwise, and
bash's hooks see it). `bosun eval` runs a pack's scenario setup commands without asking, in a temporary
directory: scenarios are pack code, so only the built-in packs, your own and a trusted project's are run.

The audit trail records every tool call with how it was authorized and how it ended, its input redacted.
It is an operator's record written on a best-effort basis, not a tamper-proof log.

## Known gaps, and why they stay

| Gap | Why |
|---|---|
| The sandbox is opt-in and partial | It covers the agent's commands on Linux and macOS, not hooks, MCP servers or Windows, and it shares the kernel (see [The boundary](#the-boundary)). A full execution plane (containers or VMs, network policy, a credential broker) is a product decision, not a patch: don't run Bosun unattended on untrusted code or as a shared service. |
| Retrieved text can steer the model (prompt injection) | No deterministic fix keeps an agent useful. What limits the damage is approval for side effects, the trust gate and the environment scrub, not a provenance system. |
| MCP trust is per server | `"trust": true` is an opt-in you write; without it every MCP tool asks, and `mcp__server__tool` rules give finer control. A server's `readOnlyHint` only lets calls the model issued together run in parallel; it grants no permission. |
| No MCP OAuth client | Static headers (with `${VAR}` expansion) work for token-based servers; servers that need OAuth discovery or refresh are not supported. |
| Memory can learn what the conversation says | The extractor sees user and assistant prose and the start of tool calls, never tool results, with credentials masked. Every write is checked by structure (key formats, passwords stated in prose, random-looking tokens, the key values Bosun holds) and refused on a match, reads are masked, and memories can be listed and deleted. A credential in no recognizable shape, stated as a plain word, can still get in. |
| Remote embeddings and reranking | Embeddings go to Voyage only with `VOYAGE_API_KEY` and `rag.paths` configured (`rag.embeddings = "fastembed"` or `"none"` keeps them local); passages go to a reranker only when `rag.rerank` is set. What is sent has credentials removed and the pack's redaction applied; the rest of the passage text does leave the machine. |
| Single user | No accounts or tenants: Bosun is not a service. Spend ceilings (`[spend]`) are a budget you set for yourself, counted from the model catalog's prices, not a billing control: a model with no known price counts as $0. |
