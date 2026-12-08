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

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from rein import textio
from rein.paths import is_within, rein_home

log = logging.getLogger(__name__)

BUILTIN_DIR = Path(__file__).parent / "builtin"
NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
ToolFamily = Literal["probe", "log_search", "incident", "runbook"]
Origin = Literal["builtin", "user", "project"]
_MAX_TEXT = 40_000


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
        try:  # (re.error isn't a ValueError: let pydantic report it like any other mistake)
            re.compile(v)
        except re.error as e:
            raise ValueError(f"invalid regex: {e}") from e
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
    redact_attachments: bool = True  # @-attached files too, not only tool results
    log_dirs: list[str] = Field(default_factory=list)  # searched by log_search without asking
    prompts: list[PackPrompt] = Field(default_factory=list)
    starters: list[str] = Field(default_factory=list)  # suggestions shown on a new chat

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME.match(v):
            raise ValueError("pack names are lowercase letters, digits and dashes (at most 32)")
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
            "redact": [*s.redact, *(p.name for p in s.redact_patterns)],
            "prompts": [{"name": p.name, "description": p.description} for p in s.prompts],
            "starters": list(s.starters),
            "runbooks": [{"name": r.name, "title": r.title} for r in self.runbooks],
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
    pack = Pack(spec, directory, origin, instructions=_read(directory / "instructions.md").strip())
    rb_dir = directory / "runbooks"
    if rb_dir.is_dir():
        for f in sorted(rb_dir.glob("*.md"))[:200]:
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
    """A project's own runbooks (``.rein/runbooks/*.md``): documentation, read on request."""
    d = root / ".rein" / "runbooks"
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.glob("*.md"))[:200]:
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
