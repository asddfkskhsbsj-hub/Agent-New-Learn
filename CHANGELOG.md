# Changelog

Bosun follows [semantic versioning](https://semver.org/) from 1.0; before that, a minor version may change
configuration or behavior, and each such change is listed here.

## Unreleased

### Changed
- Credentials in recognizable formats are redacted from what the model reads by default, without a pack
  too (`redact_credentials`, on by default). Before, only the packs turned this on. GitLab, npm, Hugging
  Face and SendGrid tokens are recognized as well.

### Fixed
- `~/.bosun` (transcripts, memory, the audit trail) is created private to you (mode 700) on Linux and macOS,
  and one left open by an earlier version is closed at the next start. With the usual umask it was readable
  by every user on the machine.

## 0.2.0 — 2026-12-14

**Renamed from rein to Bosun.** The command is `bosun`, the package `bosun-agent`. On first start, `~/.rein`
moves to `~/.bosun` (unless `~/.bosun` exists or `BOSUN_HOME` is set). A project's `.rein/` folder is
yours to rename to `.bosun/`; `REIN_*` variables are now `BOSUN_*`, and `.reinignore` is `.bosunignore`.
See [Coming from rein](README.md#coming-from-rein).

### Added
- An OS sandbox for the agent's commands (`[sandbox]`): bubblewrap on Linux, Seatbelt on macOS. Commands
  write only inside the project, can't read credentials or change git hooks and Bosun's own files, and have
  no network unless allowed. `required` mode refuses to run anything outside it.
- A network allowlist for sandboxed commands (`sandbox.allowed_hosts`): a filtering proxy that checks where
  a name resolves and connects to the address it checked.
- Spend ceilings per session (sub-agents included), day and month (`[spend]`, `--max-cost`).
- A redesigned web UI (IBM Plex, one accent color, a pack-aware home screen and header) and a terminal theme
  readable on light and dark backgrounds.
- `probe processes` reads the host's process table, with a state filter, when commands are sandboxed.
- A pack's `redact_columns` also redacts JSON, JSON Lines, YAML and key=value fields with those names, camelCase
  keys included. The `healthcare` pack adds FHIR's `family` and `given`: before this, a patient's name in a
  JSON export or a FHIR record reached the model.

### Changed
- Finance (`reconcile`): a reference and amount on several rows is paired only when dates make the pairing
  unique; reversals need one entry and its negative within the date window; splits are one row against
  many; a period with no rows in scope is `no_activity`, never `reconciled`. Everything else goes to review.
  More items now need a decision, by design: a match that can't be made uniquely is reported, not guessed.
- Ops (`incident`): evidence about a hypothesis needs a verdict; a hypothesis is confirmed only on
  supporting evidence and none against it; resolving needs the confirmed cause and how the fix was
  verified; a resolved incident's record is closed.
- Leaving the sandbox (`outside_sandbox`) always asks, whatever rules or mode allow.
- A `git pull` that changes a project pack's `pack.toml` withdraws trust, like other project configuration.

### Fixed
- Plain-HTTP requests through the allowlist proxy can no longer name another site behind an allowed address.
- A failure while preparing a sandboxed command leaves no temporary files or proxy socket behind.

## 0.1.0

The first version, as rein: terminal UI, web UI and headless mode; Anthropic and OpenAI-compatible
providers; tools for files, shell, SQL, retrieval, memory, MCP and sub-agents; permission rules and modes;
project trust; redaction and an audit trail; domain packs (`ops`, `software`, `data`, `finance`,
`healthcare`) with evaluation scenarios.
