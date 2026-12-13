"""What a workspace's selection tells the model with a prompt, for every workspace (rein.packs.WORKSPACES).

The page sends a reference (``{kind, ...ids}``); the text the model gets is built here from the server's own
data, escaped, and wrapped in a ``<workspace name=...>`` block that the replay and memory extraction treat as
rein's (rein.web.controller). A selection is refused unless the project's pack has that workspace.
"""

from __future__ import annotations

import html
from typing import TYPE_CHECKING, Any

from rein.web import reconciliation as recon

if TYPE_CHECKING:
    from rein.web.controller import WebController

MAX_IDS = 50


def prompt_context(ctl: WebController, raw: Any) -> tuple[str, str] | None:
    """(the text the model gets before the prompt, a short label for the person), or None for no selection.
    ValueError (a 400) for a malformed selection or one this project has no workspace for."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("kind"), str):
        raise ValueError("context is {kind, ...} naming a workspace")
    kind = raw["kind"]
    have = ctl.rt.pack.spec.workspace if ctl.rt.pack else None
    if kind == "reconciliation":
        return recon.prompt_context(ctl, raw)  # (checks the pack itself)
    if kind == "incident":
        if have != "incident":
            raise ValueError("this project has no incident workspace")
        return incident_context(ctl, raw)
    raise ValueError(f"no workspace {kind!r}")


def _ids(raw: Any, key: str) -> list[int]:
    v = raw.get(key) or []
    if (
        not isinstance(v, list)
        or len(v) > MAX_IDS
        or not all(isinstance(x, int) and not isinstance(x, bool) for x in v)
    ):
        raise ValueError(f"{key} is a list of at most {MAX_IDS} numbers")
    return v


def incident_context(ctl: WebController, raw: dict[str, Any]) -> tuple[str, str]:
    """The chat's incident board (session.state["incident"], rein.tools.incident) and the hypotheses and
    evidence selected on it, with each hypothesis's evidence for and against."""
    inc = ctl.session.state.get("incident")
    if not inc:
        raise ValueError("this chat has no incident")
    hyp_ids, ev_ids = set(_ids(raw, "hypotheses")), set(_ids(raw, "evidence"))
    evidence = inc.get("evidence") or []
    lines = [
        f"The person has the incident workspace open on {inc.get('id')}: {inc.get('title')} "
        f"({str(inc.get('severity', '')).upper()}, {inc.get('status')}). "
        "The board is yours to update with the incident tool; exporting the postmortem is theirs.",
    ]
    if inc.get("impact"):
        lines.append(f"Impact: {inc['impact']}")
    chosen_h = [h for h in inc.get("hypotheses") or [] if h.get("id") in hyp_ids]
    for h in chosen_h:
        lines.append(f"- Hypothesis H{h['id']} ({h.get('status')}): {h.get('text')}")
        for e in evidence:
            if e.get("hypothesis") == h["id"]:
                lines.append(
                    f"  - E{e['id']} {e.get('verdict')}: {e.get('text')} (source: {e.get('source') or 'none'})"
                )
    chosen_e = [e for e in evidence if e.get("id") in ev_ids]
    for e in chosen_e:
        about = f", {e.get('verdict')} H{e['hypothesis']}" if e.get("hypothesis") else ""
        lines.append(f"- Evidence E{e['id']}: {e.get('text')} (source: {e.get('source') or 'none'}{about})")
    inner = html.escape("\n".join(lines), quote=False)
    text = f'<workspace name="incident" id="{html.escape(str(inc.get("id")))}">\n{inner}\n</workspace>'
    n = len(chosen_h) + len(chosen_e)
    return text, (f"{n} selected item{'s' * (n != 1)} on {inc.get('id')}" if n else str(inc.get("id")))
