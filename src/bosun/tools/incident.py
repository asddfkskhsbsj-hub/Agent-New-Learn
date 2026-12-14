"""The incident board and runbooks (ops pack).

``incident`` keeps a structured record of an investigation in the session: severity and impact,
hypotheses with their status, evidence linked to the hypothesis it supports or refutes, and a
timeline of what was observed and changed. The agent works the board as it investigates; the user
sees it live, and :func:`render_postmortem` turns it into a postmortem when the incident is resolved.
It changes nothing outside bosun, so it needs no approval.

``runbook`` lists and opens the procedures of the active pack and the project (``.bosun/runbooks``).
"""

from __future__ import annotations

import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from bosun.core.events import IncidentUpdated
from bosun.core.permissions import Decision, PermissionCheck
from bosun.packs import Runbook, project_runbooks
from bosun.paths import atomic_write, project_state_dir, state_dir
from bosun.tools.base import Tool, ToolContext, ToolResult, error

Severity = Literal["sev1", "sev2", "sev3", "sev4"]
HypothesisStatus = Literal["open", "likely", "confirmed", "ruled_out"]
SEVERITY_HELP = (
    "sev1: outage or data loss; sev2: major degradation; sev3: minor or partial; sev4: no user impact"
)


class IncidentInput(BaseModel):
    action: Literal["open", "update", "hypothesis", "evidence", "timeline", "resolve", "show", "export"] = (
        Field(
            description="open a new incident; update severity/status/impact; hypothesis: add one (text) or change "
            "one's status (hypothesis_id + status); evidence: record what a check showed; timeline: record a change "
            "or event; resolve: close it with root cause and fix; show the board; export the postmortem."
        )
    )
    title: str | None = Field(None, description="open/update: short description of the problem.")
    severity: Severity | None = Field(None, description=SEVERITY_HELP)
    impact: str | None = Field(None, description="open/update: who or what is affected, and how.")
    status: Literal["investigating", "mitigated", "resolved"] | HypothesisStatus | None = Field(
        None,
        description="update: investigating or mitigated. hypothesis: open, likely, confirmed or ruled_out.",
    )
    text: str | None = Field(None, description="The hypothesis, evidence or timeline entry.")
    hypothesis_id: int | None = Field(
        None,
        description="The hypothesis this concerns. resolve: the confirmed hypothesis that is the root cause.",
    )
    verdict: Literal["supports", "refutes", "context"] | None = Field(
        None,
        description="evidence: required with hypothesis_id: does it support or refute that hypothesis, or is it "
        "only context for it.",
    )
    source: str | None = Field(
        None, description="evidence: where it came from (probe, command, file:line, URL)."
    )
    kind: Literal["observation", "change", "mitigation", "communication"] | None = Field(
        None, description="timeline: what kind of entry (a change made to a system is 'change')."
    )
    root_cause: str | None = Field(None, description="resolve: the confirmed root cause, in a sentence.")
    verification: str | None = Field(
        None,
        description="resolve: how the fix was verified after it was made: what was checked and what it showed "
        "(e.g. 'probe http /health: 200 for 10 min, 0 errors in log_search since 14:32').",
    )
    resolution: str | None = Field(None, description="resolve: what fixed it.")
    follow_ups: list[str] | None = Field(None, description="resolve: actions to prevent a recurrence.")


def _now() -> float:
    return time.time()


def _stamp(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "?"


def _clock(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "?"


def board_text(inc: dict[str, Any]) -> str:
    """The board as the model reads it."""
    lines = [
        f"{inc['id']} [{inc['severity']}, {inc['status']}] {inc['title']}",
        f"impact: {inc.get('impact') or 'not recorded'}",
        f"opened {_stamp(inc['opened_at'])}"
        + (f", resolved {_stamp(inc['resolved_at'])}" if inc.get("resolved_at") else ""),
    ]
    if inc["hypotheses"]:
        lines.append("hypotheses:")
        for h in inc["hypotheses"]:
            ev = [e for e in inc["evidence"] if e.get("hypothesis") == h["id"]]
            tally = f" (+{sum(e['verdict'] == 'supports' for e in ev)}/-{sum(e['verdict'] == 'refutes' for e in ev)})"
            lines.append(f"  H{h['id']} [{h['status']}]{tally if ev else ''} {h['text']}")
    if inc["evidence"]:
        lines.append(f"evidence ({len(inc['evidence'])}):")
        for e in inc["evidence"][-12:]:
            link = f" -> H{e['hypothesis']} {e['verdict']}" if e.get("hypothesis") else ""
            lines.append(
                f"  E{e['id']} {_clock(e['ts'])} {e['text']}{link}"
                + (f"  [{e['source']}]" if e.get("source") else "")
            )
    if inc.get("root_cause"):
        cause = f"H{inc['root_cause_hypothesis']}: " if inc.get("root_cause_hypothesis") else ""
        lines += [f"root cause: {cause}{inc['root_cause']}", f"resolution: {inc.get('resolution') or ''}"]
        if inc.get("verification"):
            lines.append(f"verified: {inc['verification']}")
    return "\n".join(lines)


class Incident(Tool):
    name = "incident"
    description = (
        "Keep the incident board while troubleshooting: open the incident (title, severity, impact), track "
        "hypotheses and their status, record each piece of evidence with its source and whether it supports "
        "or refutes a hypothesis, log changes and mitigations on the timeline, then resolve it with the root "
        "cause, fix and follow-ups and export the postmortem. A hypothesis is confirmed only with evidence that "
        "supports it and none against it; resolving needs that confirmed hypothesis and how the fix was "
        "verified (until then the incident is mitigated). The user sees the board live."
    )
    Input = IncidentInput
    plan_safe = True  # changes nothing outside bosun

    def label(self, args: IncidentInput) -> str:
        what = args.title or args.text or (f"H{args.hypothesis_id}" if args.hypothesis_id else "")
        return f"incident({args.action}{': ' + what[:60] if what else ''})"

    def permission(self, args: IncidentInput, ctx: ToolContext) -> PermissionCheck:
        return PermissionCheck(Decision.ALLOW)

    async def run(self, args: IncidentInput, ctx: ToolContext) -> ToolResult:
        st = ctx.session.state
        inc: dict[str, Any] | None = st.get("incident")
        if args.action == "open":
            if inc is not None and inc.get("status") != "resolved":
                return error(f"{inc['id']} is still open: update or resolve it first.\n\n{board_text(inc)}")
            if not args.title:
                return error("open needs a title.")
            kept = ""
            if inc is not None and not inc.get("exported"):  # a resolved board is never dropped unsaved
                kept = f" (the postmortem of {inc['id']} was saved to {_rel(export_postmortem(ctx.root, inc), ctx.root)})"
            ts = _now()
            inc = {
                # the random part keeps two chats' incidents opened in the same second apart
                "id": "INC-"
                + datetime.fromtimestamp(ts).strftime("%Y%m%d-%H%M%S")
                + "-"
                + secrets.token_hex(2),
                "title": args.title.strip()[:200],
                "severity": args.severity or "sev3",
                "status": "investigating",
                "impact": (args.impact or "").strip()[:1000],
                "opened_at": ts,
                "resolved_at": None,
                "hypotheses": [],
                "evidence": [],
                "timeline": [
                    {"ts": ts, "kind": "observation", "text": f"Incident opened: {args.title.strip()[:200]}"}
                ],
                "root_cause": "",
                "resolution": "",
                "follow_ups": [],
            }
            st["incident"] = inc
            return self._done(ctx, inc, f"Opened {inc['id']}{kept}")
        if inc is None:
            return error("There is no incident yet: open one first (action=open, title, severity, impact).")
        ts = _now()
        if args.action == "show":
            return ToolResult(board_text(inc), summary=f"{inc['id']} {inc['status']}")
        if inc["status"] == "resolved" and args.action in ("update", "hypothesis", "evidence", "resolve"):
            # The record the postmortem is made from is closed: changing its cause or findings afterwards would
            # leave a resolution that no longer matches them. (Timeline notes and the export still work.)
            return error(
                f"{inc['id']} is resolved, so its hypotheses, evidence and status are closed. If the problem is "
                "back, open a new incident (action open); to note something about this one, use timeline."
            )
        if args.action == "update":
            changes = []
            for key in ("title", "severity", "impact"):
                value = getattr(args, key)
                if value and value != inc.get(key):
                    inc[key] = value.strip()[:1000] if isinstance(value, str) else value
                    changes.append(f"{key} → {inc[key]}")
            if args.status in ("investigating", "mitigated") and args.status != inc["status"]:
                inc["status"] = args.status
                changes.append(f"status → {args.status}")
            if not changes:
                return error(
                    "update needs a new title, severity, impact, or status (investigating or mitigated)."
                )
            inc["timeline"].append({"ts": ts, "kind": "observation", "text": "; ".join(changes)})
            return self._done(ctx, inc, "Updated: " + "; ".join(changes))
        if args.action == "hypothesis":
            if args.hypothesis_id is None:
                if not args.text:
                    return error("hypothesis needs text (a new one) or hypothesis_id and status (an update).")
                hid = len(inc["hypotheses"]) + 1
                inc["hypotheses"].append(
                    {"id": hid, "text": args.text.strip()[:500], "status": "open", "updated_at": ts}
                )
                return self._done(ctx, inc, f"Added H{hid}")
            h = next((x for x in inc["hypotheses"] if x["id"] == args.hypothesis_id), None)
            if h is None:
                return error(f"No hypothesis H{args.hypothesis_id}.")
            if args.status not in ("open", "likely", "confirmed", "ruled_out"):
                return error("A hypothesis status is open, likely, confirmed or ruled_out.")
            if args.status == "confirmed" and (problem := _unconfirmable(inc, h)):
                return error(f"H{h['id']} stays {h['status']}: {problem}")
            h["status"], h["updated_at"] = args.status, ts
            if args.text:
                h["note"] = args.text.strip()[:500]
            inc["timeline"].append(
                {"ts": ts, "kind": "observation", "text": f"H{h['id']} {args.status}: {h['text']}"}
            )
            return self._done(ctx, inc, f"H{h['id']} is {args.status}")
        if args.action == "evidence":
            if not args.text:
                return error("evidence needs text: what the check showed.")
            if args.hypothesis_id is not None and not any(
                x["id"] == args.hypothesis_id for x in inc["hypotheses"]
            ):
                return error(f"No hypothesis H{args.hypothesis_id}.")
            # What a finding means for a hypothesis is the model's call to state, never a default: evidence that
            # refutes one must not be counted as support because the verdict was left out.
            if args.hypothesis_id is not None and args.verdict is None:
                return error(
                    f"Evidence about H{args.hypothesis_id} needs a verdict: supports, refutes or context. "
                    "Nothing was recorded."
                )
            if args.hypothesis_id is None and args.verdict in ("supports", "refutes"):
                return error(
                    f"A verdict of {args.verdict} needs hypothesis_id, the hypothesis it is about. Nothing was recorded."
                )
            eid = len(inc["evidence"]) + 1
            inc["evidence"].append(
                {
                    "id": eid,
                    "ts": ts,
                    "text": args.text.strip()[:1000],
                    "source": (args.source or "").strip()[:300],
                    "hypothesis": args.hypothesis_id,
                    "verdict": args.verdict or "context",
                }
            )
            return self._done(ctx, inc, f"Recorded E{eid}")
        if args.action == "timeline":
            if not args.text:
                return error("timeline needs text.")
            inc["timeline"].append(
                {"ts": ts, "kind": args.kind or "observation", "text": args.text.strip()[:1000]}
            )
            return self._done(ctx, inc, "Added to the timeline")
        if args.action == "resolve":
            if not args.root_cause or not args.resolution:
                return error("resolve needs root_cause and resolution (follow_ups are recommended).")
            cause = next((x for x in inc["hypotheses"] if x["id"] == args.hypothesis_id), None)
            if (
                cause is not None
                and cause["status"] == "confirmed"
                and (problem := _unconfirmable(inc, cause))
            ):
                # (evidence recorded after it was confirmed can go against it)
                return error(f"H{cause['id']} can't be the root cause now: {problem}")
            if cause is None or cause["status"] != "confirmed":
                confirmed = [f"H{x['id']}" for x in inc["hypotheses"] if x["status"] == "confirmed"]
                return error(
                    "resolve needs hypothesis_id: the confirmed hypothesis that is the root cause"
                    + (f" ({', '.join(confirmed)} is confirmed)" if confirmed else " (none is confirmed yet)")
                    + ". Until the cause is confirmed by evidence, set the incident to mitigated (action update)."
                )
            if not (args.verification or "").strip():
                return error(
                    "resolve needs verification: what you checked after the fix and what it showed. A fix that "
                    "wasn't verified leaves the incident mitigated (action update)."
                )
            inc.update(
                status="resolved",
                resolved_at=ts,
                root_cause=args.root_cause.strip()[:2000],
                root_cause_hypothesis=cause["id"],
                verification=(args.verification or "").strip()[:2000],
                resolution=args.resolution.strip()[:2000],
                follow_ups=[f.strip()[:300] for f in (args.follow_ups or []) if f.strip()][:20],
            )
            inc["timeline"].append(
                {"ts": ts, "kind": "mitigation", "text": f"Resolved: {inc['resolution'][:300]}"}
            )
            return self._done(ctx, inc, f"Resolved {inc['id']}")
        if args.action == "export":
            rel = _rel(export_postmortem(ctx.root, inc), ctx.root)
            return ToolResult(
                f"Postmortem written to {rel}.", summary=rel, preview=render_postmortem(inc)[:3000]
            )
        return error(f"Unknown action {args.action}.")

    def _done(self, ctx: ToolContext, inc: dict[str, Any], what: str) -> ToolResult:
        ctx.emit(IncidentUpdated(dict(inc)))
        return ToolResult(f"{what}.\n\n{board_text(inc)}", summary=what)


def _duration(inc: dict[str, Any]) -> str:
    end = inc.get("resolved_at") or _now()
    mins = int((end - inc["opened_at"]) // 60)
    return f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"


def render_postmortem(inc: dict[str, Any]) -> str:
    """A blameless postmortem in Markdown, from the board."""
    out = [
        f"# Postmortem: {inc['title']}",
        "",
        f"**{inc['id']}** · severity {inc['severity']} · {inc['status']} · duration {_duration(inc)}",
        "",
        f"Opened {_stamp(inc['opened_at'])}"
        + (f" · resolved {_stamp(inc['resolved_at'])}" if inc.get("resolved_at") else ""),
        "",
        "## Impact",
        inc.get("impact") or "_Not recorded._",
        "",
        "## Root cause",
        inc.get("root_cause") or "_Not determined yet._",
        *_cause_evidence(inc),
        "",
        "## Resolution",
        inc.get("resolution") or "_Not resolved yet._",
        "",
        "## Verification",
        inc.get("verification") or "_Not verified._",
        "",
        "## Timeline",
        "| Time | Kind | Entry |",
        "|---|---|---|",
        *(f"| {_stamp(t['ts'])} | {t['kind']} | {_cell(t['text'])} |" for t in inc["timeline"]),
    ]
    if inc["hypotheses"]:
        out += ["", "## Hypotheses", "| | Status | Hypothesis | Evidence |", "|---|---|---|---|"]
        for h in inc["hypotheses"]:
            ev = [e for e in inc["evidence"] if e.get("hypothesis") == h["id"]]
            tally = ", ".join(f"E{e['id']} {e['verdict']}" for e in ev) or "none"
            out.append(f"| H{h['id']} | {h['status']} | {_cell(h['text'])} | {tally} |")
    if inc["evidence"]:
        out += ["", "## Evidence"]
        out += [
            f"- **E{e['id']}** ({_stamp(e['ts'])}) {e['text']}"
            + (f" — _{e['source']}_" if e.get("source") else "")
            for e in inc["evidence"]
        ]
    out += ["", "## Follow-ups"]
    out += [f"- [ ] {f}" for f in inc.get("follow_ups") or []] or ["_None recorded._"]
    out += [
        "",
        "_Generated by bosun from the incident board. The root cause, its evidence and the verification are as "
        "the agent recorded them: review them before you publish this._",
        "",
    ]
    return "\n".join(out)


def _unconfirmable(inc: dict[str, Any], h: dict[str, Any]) -> str | None:
    """Why ``h`` can't be confirmed (None: it can): a confirmed hypothesis has evidence for it and none against."""
    ev = [e for e in inc["evidence"] if e.get("hypothesis") == h["id"]]
    against = [f"E{e['id']}" for e in ev if e["verdict"] == "refutes"]
    if against:
        return (
            f"evidence refutes it ({', '.join(against)}). Rule it out, or add a hypothesis that accounts for that "
            "evidence."
        )
    if not any(e["verdict"] == "supports" for e in ev):
        return "no evidence supports it yet. Record what shows it (evidence with hypothesis_id and verdict supports)."
    return None


def _cause_evidence(inc: dict[str, Any]) -> list[str]:
    hid = inc.get("root_cause_hypothesis")
    if not hid:
        return []
    ev = [f"E{e['id']}" for e in inc["evidence"] if e.get("hypothesis") == hid and e["verdict"] == "supports"]
    return ["", f"Confirmed hypothesis H{hid}, supported by {', '.join(ev) or 'no recorded evidence'}."]


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def export_postmortem(root: Path, inc: dict[str, Any]) -> Path:
    project_state_dir(root)
    d = state_dir(root, "incidents")
    slug = re.sub(r"[^a-z0-9]+", "-", inc["title"].lower()).strip("-")[:40] or "incident"
    path = d / f"{inc['id']}-{slug}.md"
    atomic_write(path, render_postmortem(inc).encode("utf-8"))
    inc["exported"] = path.name
    return path


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


# ---------------------------------------------------------------------------- runbooks


class RunbookInput(BaseModel):
    action: Literal["list", "read", "find"] = Field(
        description="list all, read one by name, or find by symptoms."
    )
    name: str | None = Field(None, description="read: the runbook's name.")
    query: str | None = Field(None, description="find: symptoms or error text.")


def all_runbooks(ctx: ToolContext) -> list[Runbook]:
    pack = ctx.services.pack
    found = list(pack.runbooks) if pack is not None else []
    names = {r.name for r in found}
    return found + [r for r in project_runbooks(ctx.root) if r.name not in names]


class Runbooks(Tool):
    name = "runbook"
    description = (
        "List, find or read runbooks: the step-by-step procedures of the active domain pack and of this "
        "project (.bosun/runbooks). Check for a matching runbook before improvising a procedure."
    )
    Input = RunbookInput
    read_only = True

    def label(self, args: RunbookInput) -> str:
        return f"runbook({args.action}{' ' + (args.name or args.query or '') if (args.name or args.query) else ''})"

    async def run(self, args: RunbookInput, ctx: ToolContext) -> ToolResult:
        books = all_runbooks(ctx)
        if args.action == "read":
            rb = next((r for r in books if r.name == args.name), None)
            if rb is None:
                return error(
                    f"No runbook {args.name!r}. Available: {', '.join(r.name for r in books) or 'none'}."
                )
            return ToolResult(f"# {rb.title}\n(source: {rb.source})\n\n{rb.body}", summary=rb.title)
        if args.action == "find":
            words = set(re.findall(r"[a-z0-9]{3,}", (args.query or "").lower()))
            if not words:
                return error("find needs a query.")

            def score(r: Runbook) -> int:
                trig = " ".join(r.triggers).lower()
                return sum(
                    3 * (w in trig) + 2 * (w in r.title.lower()) + (w in r.body.lower()) for w in words
                )

            ranked = [r for r in sorted(books, key=score, reverse=True) if score(r) > 0][:5]
            if not ranked:
                return ToolResult(
                    "No runbook matches; investigate from first principles.", summary="no match"
                )
            return ToolResult(
                "\n".join(
                    f"- {r.name}: {r.title}" + (f" [{', '.join(r.triggers)}]" if r.triggers else "")
                    for r in ranked
                ),
                summary=f"{len(ranked)} matches",
            )
        if not books:
            return ToolResult(
                "No runbooks: the pack has none and the project has no .bosun/runbooks.", summary="none"
            )
        return ToolResult(
            "\n".join(
                f"- {r.name}: {r.title} ({r.source})" + (f" [{', '.join(r.triggers)}]" if r.triggers else "")
                for r in books
            ),
            summary=f"{len(books)} runbooks",
        )
