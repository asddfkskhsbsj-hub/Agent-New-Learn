# Changelog

What changed in each release of rein, newest first. Versions follow [Semantic Versioning](https://semver.org);
while rein is 0.x, a minor version can change configuration or stored formats (the entry says how to move).
How a release is made: [CONTRIBUTING.md](CONTRIBUTING.md#releasing).

## Unreleased (0.2.0)

### Added

- **The reconciliation workspace** (finance pack, `rein web`): one saved report worked to sign-off. The
  tie-out per currency with what is explained, a queue of the open rows where you match rows by hand or say
  what each is (a timing difference, an adjustment, the other side's error, under investigation) with a
  reason, a sign-off pinned to the report's SHA-256 (the report is closed until reopened with a reason), and a
  Markdown workpaper. Recorded in `.rein/reconciliations/review.jsonl` and the audit trail; the model can't
  make any of it.
- **Workspaces** in `rein web`: a pack can name one (`workspace = "reconciliation"` in `pack.toml`); its
  projects open there, with the agent docked beside it and told what you select. A switch gives the chat the
  full width, remembered per project.
- **A sandbox for commands** (`shell.sandbox`, default `auto`): bash and `run_checks` run in bubblewrap
  (Linux) or `sandbox-exec` (macOS). Read-only commands write nothing, reach no network and see no credential
  files; approved commands write only in the workspace and package caches; on Linux none can read the
  environment or memory of rein or the shells it came from. `strict` refuses to run without a sandbox. A
  project's config can only make it stricter.
- **rein-desktop** and `rein web --app`: the workbench in a window of its own, closing with it. Release
  builds for Windows, macOS and Linux (PyInstaller), each checked by running it before it ships.
- **Releases**: a tagged version is checked against the package and this changelog, tested, built and
  published as a GitHub release by `.github/workflows/release.yml`.

- **Evidence in the reconciliation workspace**: every open row opens, by a click, onto where it is in its
  file, what it says, why the rules left it open, what was concluded about it by whom and when, and every
  earlier conclusion. A Matched tab shows each match with its rule and the basis it rests on, and who made a
  match by hand. Matches by hand and dispositions record who made them.

- **The incident workspace** (ops pack): the chat's incident board as a workbench: severity and status, the
  hypotheses with the evidence for and against each, the evidence with its sources, the timeline, the
  resolution, and the postmortem export. Ticked hypotheses and evidence go to the agent with your next
  message.

### Changed

- Workspaces share one kit (`workspaces/kit.js`) and one server-side builder of what a selection tells the
  model (`web/workspaces.py`).

- The web UI follows one set of scales: spacing in multiples of 4, radii 4/8/12/16/20 (nested ones
  concentric), icons 16, controls 32, rows 36, type 12/13/14/16. The sidebar has one left line and rhythm;
  the mode switch is two icons in its top row; its foot is a menu of the settings people open most.
- The reconciliation workspace's title, state and actions sit in the bar (secondary actions in a `⋯` menu);
  on a phone each row is a card with every field shown, the reference included. Nothing is shown only on
  hover.

- Commands now run sandboxed where bubblewrap or `sandbox-exec` is available: a tool that writes outside the
  project and the usual caches needs that folder in `shell.sandbox_writable` (or `shell.sandbox = "off"`).
- A browser rein opens gets a one-time launch code instead of the token on its command line.
- The web page is native ES modules (`web/static/js/`), replacing `app.js`, `views.js` and `md.js`.
- The version lives only in `src/rein/__init__.py`.

## 0.1.0 - 2026-12-13

The first version: the agent loop, providers, tools and safety model, three frontends, and domain packs.

- The harness: an append-only transcript, server-side compaction and tool-result clearing, the Anthropic
  Messages API and OpenAI-compatible providers (OpenAI, Gemini, DeepSeek, OpenRouter, Ollama, vLLM),
  sub-agents, hooks, MCP, SQL with read-only enforced by the database, retrieval with BM25 and embeddings,
  and long-term memory that refuses credentials.
- Permissions: approvals for every side effect, a read-only command allowlist, project trust, and a
  redactor for everything a tool returns, shows or saves.
- Frontends: the terminal UI, `rein web` (projects, artifacts, an activity panel, usage and settings),
  and headless `rein -p`.
- Domain packs `ops`, `software`, `data`, `finance` and `healthcare`, each with scenarios `rein eval` runs.
