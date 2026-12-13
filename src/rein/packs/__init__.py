"""Domain packs: what turns the general harness into an agent for one kind of work.

A pack is a directory of plain files, never code:

    pack.toml         name, title, the tool families it enables, permission rules, redaction,
                      prompt templates, starter prompts
    instructions.md   how to work in this domain (added to the system prompt of new chats)
    runbooks/*.md     procedures the agent looks up with the runbook tool
    prompts/*.md      prompt templates, usable as /name

rein ships ``ops`` (incident troubleshooting), ``finance`` and ``healthcare``. Your own packs live in
``~/.rein/packs/<name>/`` (a pack there replaces a built-in one of the same name); a project's
``.rein/packs/<name>/`` takes effect only when the project is trusted, and never replaces a pack of
yours or a built-in one. Packs add tools only from rein's own tool families: code comes from MCP
servers, which have their own trust gate.
"""

from __future__ import annotations

import logging
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from rein import textio
from rein.paths import is_within, rein_home
from rein.tools.families import ToolFamily

log = logging.getLogger(__name__)

BUILTIN_DIR = Path(__file__).parent / "builtin"
NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
Origin = Literal["builtin", "user", "project"]
_MAX_TEXT = 40_000
# Workspaces a pack can name, and the tool family each one works on (its work objects come from that tool).
WORKSPACES: dict[str, str] = {"reconciliation": "reconcile", "incident": "incident"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PackPrompt(_Strict):
    name: str
    description: str = ""
    file: str

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME.match(v):
            raise ValueError("prompt names are lowercase letters, digits and dashes")
        return v


class RedactPattern(_Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    regex: str

    @field_validator("regex")
    @classmethod
    def _compiles(cls, v: str) -> str:
        # It runs on every tool result automatically, so it must be safe, not only valid. Here its structure
        # (parsing only); load_pack then measures it in a worker process that is killed at a deadline.
        from rein.regexsafe import check

        check(v)
        return v


class PackPermissions(_Strict):
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)


class PackSpec(_Strict):
    name: str
    title: str
    description: str = ""
    tools: list[ToolFamily] = Field(default_factory=list)
    permissions: PackPermissions = Field(default_factory=PackPermissions)
    redact: list[str] = Field(default_factory=list)  # built-in kinds, see rein.redact.KINDS
    redact_patterns: list[RedactPattern] = Field(default_factory=list)
    # Table columns to redact by header (kind -> header names, globs): `mrn = ["mrn", "medical_record*"]`
    # redacts the cells under those headers in CSV/TSV text, read_file output and SQL results, which value
    # patterns can't recognize (a record number, a name). See rein.redact.columns.
    redact_columns: dict[str, list[str]] = Field(default_factory=dict)
    redact_attachments: bool = True  # @-attached files too, not only tool results
    # Images and PDFs can't be checked by text patterns: "withhold" keeps them from the model (tool results
    # and attachments), for packs whose data must not leave the machine unredacted.
    images: Literal["send", "withhold"] = "send"
    # "local": the model, embeddings and reranker must be on this machine or a private network, unless your
    # own ~/.rein/config.toml has [packs.<name>] allow_remote = true (rein.residency).
    models: Literal["any", "local"] = "any"
    log_dirs: list[str] = Field(default_factory=list)  # searched by log_search without asking
    prompts: list[PackPrompt] = Field(default_factory=list)
    starters: list[str] = Field(default_factory=list)  # suggestions shown on a new chat
    # A workbench of rein's own for this kind of work, shown in the web UI next to the agent (WORKSPACES).
    workspace: Literal["reconciliation", "incident"] | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME.match(v):
            raise ValueError("pack names are lowercase letters, digits and dashes (at most 32)")
        return v

    @model_validator(mode="after")
    def _workspace_tools(self) -> PackSpec:
        needs = WORKSPACES.get(self.workspace) if self.workspace else None
        if needs is not None and needs not in self.tools:
            raise ValueError(f"workspace {self.workspace!r} works on the {needs!r} tool: add it to tools")
        return self

    @field_validator("redact_columns")
    @classmethod
    def _columns(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        for kind, headers in v.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", kind):
                raise ValueError(f"redact_columns: {kind!r} is not a kind name (lowercase, at most 32)")
            if not headers:
                raise ValueError(f"redact_columns.{kind}: name at least one header")
            for h in headers:
                if not re.fullmatch(r"[a-z0-9_*?]{1,64}", h):
                    raise ValueError(
                        f"redact_columns.{kind}: {h!r}: lowercase letters, digits, _ and the globs * and ?"
                    )
        return v


@dataclass
class Runbook:
    name: str
    title: str
    triggers: list[str]
    body: str
    source: str  # where it came from, for the model and the UI


@dataclass
class Pack:
    spec: PackSpec
    dir: Path
    origin: Origin
    instructions: str = ""
    runbooks: list[Runbook] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.spec.name

    def prompt_text(self, name: str) -> str | None:
        """A prompt template's text (read from inside the pack only)."""
        for p in self.spec.prompts:
            if p.name == name:
                path = (self.dir / p.file).resolve()
                if not is_within(path, self.dir.resolve()) or not path.is_file():
                    return None
                return _read(path)
        return None

    def summary(self) -> dict[str, object]:
        s = self.spec
        return {
            "name": s.name,
            "title": s.title,
            "description": s.description,
            "origin": self.origin,
            "tools": list(s.tools),
            "redact": list(
                dict.fromkeys([*s.redact, *(p.name for p in s.redact_patterns), *s.redact_columns])
            ),
            "prompts": [{"name": p.name, "description": p.description} for p in s.prompts],
            "starters": list(s.starters),
            "runbooks": [{"name": r.name, "title": r.title} for r in self.runbooks],
            "workspace": s.workspace,
        }


@dataclass
class PackProblem:
    name: str
    origin: Origin
    error: str


def _read(path: Path) -> str:
    try:
        return textio.printable(textio.read_text(path, limit=4 * _MAX_TEXT).text)[:_MAX_TEXT]
    except OSError:
        return ""


def _runbook_files(directory: Path) -> list[Path]:
    """The ``*.md`` files directly in ``directory``: regular files only, never symlinks.

    Project runbooks are read whether or not the project is trusted (they are documentation), and git
    stores symlinks, so a cloned repository could otherwise point ``deploy.md`` at ``~/.ssh/id_ed25519``
    and have its first line put in the system prompt."""
    if not directory.is_dir() or directory.is_symlink():
        return []
    out = []
    for f in sorted(directory.glob("*.md"))[:200]:
        if not f.is_symlink() and f.is_file() and f.resolve().parent == directory.resolve():
            out.append(f)
    return out


def parse_runbook(path: Path, source: str) -> Runbook | None:
    """A Markdown runbook; optional front matter gives ``title:`` and ``triggers:`` (comma-separated)."""
    text = _read(path)
    if not text.strip():
        return None
    title, triggers, body = "", [], text
    if text.startswith("---") and text.count("---") >= 2:
        _, front, body = text.split("---", 2)
        for line in front.splitlines():
            key, _, value = line.partition(":")
            if key.strip().lower() == "title":
                title = value.strip()
            elif key.strip().lower() == "triggers":
                triggers = [t.strip() for t in value.split(",") if t.strip()]
    if not title:
        first = body.strip().splitlines()[0] if body.strip() else path.stem
        title = first.lstrip("# ").strip() or path.stem
    return Runbook(path.stem, title, triggers, body.strip(), source)


def load_pack(directory: Path, origin: Origin) -> Pack:
    """Read one pack directory; raises ValueError with a readable message when it is malformed."""
    manifest = directory / "pack.toml"
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8-sig"))
        spec = PackSpec.model_validate(data)
    except FileNotFoundError as e:
        raise ValueError("no pack.toml") from e
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
        raise ValueError(f"pack.toml: {e}") from e
    except ValidationError as e:
        raise ValueError(
            "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:4])
        ) from e
    if spec.name != directory.name:
        raise ValueError(f"name {spec.name!r} must match its directory ({directory.name})")
    from rein.redact import KINDS  # (no import cycle at module load)

    unknown = [k for k in spec.redact if k not in KINDS]
    if unknown:
        raise ValueError(f"unknown redaction kinds {unknown}; known: {', '.join(sorted(KINDS))}")
    if spec.redact_patterns:  # measured in a worker that is killed at its deadline (never in this process)
        from rein.regexsafe import validate

        verdicts = validate([p.regex for p in spec.redact_patterns])
        bad = [
            f"redact_patterns {p.name}: {verdicts[p.regex]}"
            for p in spec.redact_patterns
            if verdicts[p.regex]
        ]
        if bad:
            raise ValueError("; ".join(bad))
    pack = Pack(spec, directory, origin, instructions=_read(directory / "instructions.md").strip())
    for f in _runbook_files(directory / "runbooks"):
        if (rb := parse_runbook(f, f"{spec.name} pack")) is not None:
            pack.runbooks.append(rb)
    return pack


def pack_dirs(root: Path | None, *, trusted: bool) -> list[tuple[Origin, Path]]:
    """Where packs come from, lowest precedence first."""
    dirs: list[tuple[Origin, Path]] = [("builtin", BUILTIN_DIR), ("user", rein_home() / "packs")]
    if root is not None and trusted:
        dirs.append(("project", root / ".rein" / "packs"))
    return dirs


def available_packs(root: Path | None, *, trusted: bool) -> tuple[dict[str, Pack], list[PackProblem]]:
    """Every pack that can be used here, by name, and the ones that could not be read.

    A user pack replaces a built-in one of the same name (your own choice); a project pack never
    replaces either, so a repository can't swap out the ``ops`` pack you rely on.
    """
    packs: dict[str, Pack] = {}
    problems: list[PackProblem] = []
    for origin, base in pack_dirs(root, trusted=trusted):
        if not base.is_dir():
            continue
        for d in sorted(p for p in base.iterdir() if p.is_dir() and NAME.match(p.name)):
            if origin == "project" and d.name in packs:
                problems.append(PackProblem(d.name, origin, "a pack of yours or rein's has this name"))
                continue
            try:
                packs[d.name] = load_pack(d, origin)
            except ValueError as e:
                problems.append(PackProblem(d.name, origin, str(e)))
                log.warning("pack %s (%s) skipped: %s", d.name, origin, e)
    return packs, problems


def resolve_pack(name: str | None, root: Path | None, *, trusted: bool) -> Pack | None:
    """The pack called ``name`` ("" / "none" / None: no pack); raises ValueError when unknown."""
    if not name or name == "none":
        return None
    packs, problems = available_packs(root, trusted=trusted)
    if name in packs:
        return packs[name]
    why = next((p.error for p in problems if p.name == name), None)
    known = ", ".join(sorted(packs)) or "none"
    raise ValueError(f"pack {name!r} {'is malformed: ' + why if why else 'not found'} (available: {known})")


def project_runbooks(root: Path) -> list[Runbook]:
    """A trusted project's own runbooks (``.rein/runbooks/*.md``), read on request.

    Their titles go into the system prompt and their text to the model when asked for, so an untrusted
    repository gets no say in either (like its config, they apply once you trust the project)."""
    from rein import trust  # (no import cycle at module load)

    if not trust.is_trusted(root):
        return []
    out = []
    for f in _runbook_files(root / ".rein" / "runbooks"):
        if (rb := parse_runbook(f, "project")) is not None:
            out.append(rb)
    return out


def pack_prompt_block(pack: Pack, runbooks: list[Runbook]) -> list[str]:
    """The system prompt's part for a pack: its instructions and the runbooks the agent can open."""
    lines = [
        f'<domain-pack name="{pack.name}" title="{pack.spec.title}">',
        pack.instructions or pack.spec.description,
    ]
    if runbooks:
        lines.append("Runbooks you can open with the runbook tool (name: title [triggers]):")
        for rb in runbooks[:80]:
            trig = f" [{', '.join(rb.triggers[:6])}]" if rb.triggers else ""
            lines.append(f"- {rb.name}: {rb.title}{trig}")
    lines.append("</domain-pack>")
    return lines
