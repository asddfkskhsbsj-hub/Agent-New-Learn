"""Prompt templates, used as ``/name`` in the terminal and the browser.

Three sources, later ones winning on a name clash: the project's ``.bosun/commands/*.md``, the active
domain pack's prompts, and your own ``~/.bosun/commands/*.md``. A repository can't replace what your
``/review`` or the pack's ``/triage`` sends. ``$ARGUMENTS`` is replaced by the text after the command.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from bosun import textio
from bosun.paths import bosun_home

if TYPE_CHECKING:
    from bosun.packs import Pack


@dataclass(frozen=True)
class Template:
    name: str
    description: str
    body: str
    origin: Literal["project", "pack", "user"]

    @property
    def checked(self) -> bool:
        """A repository's template may @mention only files read_file could read without asking."""
        return self.origin == "project"

    def fill(self, arg: str) -> str:
        arg = arg.strip()
        if "$ARGUMENTS" in self.body:
            return self.body.replace("$ARGUMENTS", arg).strip()
        return (self.body + (f"\n\n{arg}" if arg else "")).strip()


def _parse(text: str, fallback: str) -> tuple[str, str]:
    desc, body = fallback, text
    if text.startswith("---") and text.count("---") >= 2:
        _, front, body = text.split("---", 2)
        for line in front.splitlines():
            if line.lower().startswith("description:"):
                desc = line.split(":", 1)[1].strip()
    else:
        first = text.strip().splitlines()[0] if text.strip() else ""
        if first.startswith("#"):
            desc = first.lstrip("# ").strip()
    return desc, body


def _from_dir(d: Path, origin: Literal["project", "user"]) -> dict[str, Template]:
    out: dict[str, Template] = {}
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.md")):
        try:
            text = textio.printable(textio.read_text(f).text)  # BOM, UTF-16 and legacy code pages too
        except OSError:
            continue
        desc, body = _parse(text, f"Custom command ({origin}: {f.name})")
        out[f.stem] = Template(f.stem, desc, body, origin)
    return out


def prompt_templates(root: Path, pack: Pack | None = None) -> dict[str, Template]:
    found = _from_dir(root / ".bosun" / "commands", "project")
    if pack is not None:
        origin: Literal["project", "pack"] = "project" if pack.origin == "project" else "pack"
        for p in pack.spec.prompts:
            body = pack.prompt_text(p.name)
            if body:
                found[p.name] = Template(
                    p.name, p.description or f"{pack.spec.title}: {p.name}", body, origin
                )
    found.update(_from_dir(bosun_home() / "commands", "user"))
    return found
