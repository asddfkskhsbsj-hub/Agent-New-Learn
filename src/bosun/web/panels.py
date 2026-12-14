"""What the browser's side panels, views and settings show: read from the runtime, never from the page.

Each function takes the active :class:`~bosun.web.controller.WebController` and returns plain JSON.
Files are served only from inside the project, never ones that look like secrets, and at most 1 MB of
text; anything else answers with its metadata.
"""

from __future__ import annotations

import difflib
import os
import platform
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import bosun
from bosun import projects, textio, trust
from bosun.config import granted_rules, revoke_allow_rule
from bosun.core.messages import blocks
from bosun.core.session import SessionNotFound
from bosun.credentials import mask
from bosun.packs import available_packs, project_runbooks
from bosun.paths import bosun_home, is_within
from bosun.providers import profiles, route
from bosun.templates import prompt_templates
from bosun.tools.walk import _load_spec, looks_secret

if TYPE_CHECKING:
    from bosun.web.controller import WebController

MAX_FILE = 1_000_000
MAX_INSTRUCTIONS = 24_000
MAX_LISTING = 500
HIDDEN_DIRS = {".git", ".hg", ".svn"}  # version-control internals; everything else is listed


# ---------------------------------------------------------------------------- files


def _inside(ctl: WebController, rel: str) -> Path:
    if not isinstance(rel, str) or len(rel) > 1000 or "\x00" in rel:
        raise ValueError("invalid path")
    root = ctl.rt.root.resolve()
    p = (root / rel).resolve()
    if not is_within(p, root):
        raise ValueError("only files inside the project are shown here")
    return p


def _rel(ctl: WebController, p: Path) -> str:
    rel = p.resolve().relative_to(ctl.rt.root.resolve()).as_posix()
    return "" if rel == "." else rel


def library(ctl: WebController, rel: str = "") -> dict[str, Any]:
    """One directory of the project: folders first; ignored and secret-looking entries flagged."""
    d = _inside(ctl, rel or ".")
    if not d.is_dir():
        raise ValueError("not a folder")
    root = ctl.rt.root.resolve()
    specs = [(base, s) for base in [root, *([d] if d != root else [])] if (s := _load_spec(base)) is not None]

    def ignored(p: Path, is_dir: bool) -> bool:
        for base, spec in specs:
            try:
                r = p.relative_to(base).as_posix() + ("/" if is_dir else "")
            except ValueError:
                continue
            if spec.match_file(r):
                return True
        return False

    entries = []
    try:
        scan = sorted(os.scandir(d), key=lambda x: (not x.is_dir(follow_symlinks=False), x.name.lower()))
    except OSError as err:
        raise ValueError(f"cannot list it: {err.strerror or err}") from err
    for ent in scan[:MAX_LISTING]:
        p = Path(ent.path)
        is_dir = ent.is_dir(follow_symlinks=False)
        if is_dir and ent.name in HIDDEN_DIRS:
            continue
        try:
            st = ent.stat(follow_symlinks=False)
        except OSError:
            continue
        entries.append(
            {
                "name": ent.name,
                "path": _rel(ctl, p) if not ent.is_symlink() else (Path(rel) / ent.name).as_posix(),
                "dir": is_dir,
                "size": st.st_size if not is_dir else None,
                "modified": st.st_mtime,
                "ignored": ignored(p, is_dir),
                "secret": looks_secret(p),
                "link": ent.is_symlink(),
            }
        )
    parent = None if d == root else _rel(ctl, d.parent)
    return {
        "path": "" if d == root else _rel(ctl, d),
        "parent": parent,
        "entries": entries,
        "more": len(scan) > MAX_LISTING,
    }


def read_file(ctl: WebController, rel: str) -> dict[str, Any]:
    p = _inside(ctl, rel)
    if not p.is_file():
        raise ValueError("not a file")
    st = p.stat()
    info: dict[str, Any] = {"path": _rel(ctl, p), "size": st.st_size, "modified": st.st_mtime}
    if ctl.rt.settings.permissions.protect_secrets and looks_secret(p):
        return {
            **info,
            "text": None,
            "reason": "This file looks like it holds secrets, so it isn't shown here.",
        }
    with textio.open_regular(p) as f:
        head = f.read(8192)
    if textio.looks_binary(head):
        return {**info, "text": None, "reason": "Binary file."}
    from bosun.tools.reconcile import saved_display

    if (shown := saved_display(ctl.rt.root, info["path"])) is not None:  # a reconciliation report: its view
        return {**info, "text": None, "display": shown}
    decoded = textio.read_text(p, limit=MAX_FILE)
    return {**info, "text": textio.printable(decoded.text), "truncated": st.st_size > MAX_FILE}


# ---------------------------------------------------------------------------- artifacts and changes


def _tool_uses(ctl: WebController) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """(tool_use, its tool_result) for every call in this chat."""
    results: dict[str, dict[str, Any]] = {}
    uses: list[dict[str, Any]] = []
    for m in ctl.session.messages:
        for b in blocks(m):
            if b.get("type") == "tool_use":
                uses.append(b)
            elif b.get("type") == "tool_result":
                results[str(b.get("tool_use_id"))] = b
    return [(u, results.get(str(u.get("id")))) for u in uses]


def changes(ctl: WebController) -> dict[str, Any]:
    """The files this chat changed, each with its edits as small unified diffs."""
    files: dict[str, dict[str, Any]] = {}
    for use, result in _tool_uses(ctl):
        name, inp = use.get("name"), use.get("input") or {}
        if name not in ("edit_file", "write_file") or not isinstance(inp.get("path"), str):
            continue
        if result is None or result.get("is_error"):
            continue  # denied or failed: nothing changed
        path = inp["path"]
        entry = files.setdefault(path, {"path": path, "edits": [], "exists": (ctl.rt.root / path).exists()})
        if name == "edit_file":
            old, new = str(inp.get("old_string", "")), str(inp.get("new_string", ""))
            diff = "\n".join(
                difflib.unified_diff(old.splitlines(), new.splitlines(), "before", "after", n=2, lineterm="")
            )
            entry["edits"].append(
                {"kind": "edit", "diff": diff[:20_000], "all": bool(inp.get("replace_all"))}
            )
        else:
            content = str(inp.get("content", ""))
            entry["edits"].append(
                {
                    "kind": "write",
                    "lines": content.count("\n") + (not content.endswith("\n")),
                    "preview": content[:4000],
                }
            )
    return {"files": list(files.values())}


def artifacts(ctl: WebController) -> dict[str, Any]:
    """What the agent produced in this project: postmortems, saved outputs, reconciliation reports and files
    it wrote or edited."""
    root = ctl.rt.root
    found: dict[str, dict[str, Any]] = {}

    def add(p: Path, kind: str, origin: str) -> None:
        if not is_within(p, root.resolve()):
            return  # a link out of the project: not shown (and not readable through read_file either)
        try:
            st = p.stat()
        except OSError:
            return
        rel = _rel(ctl, p)
        found.setdefault(
            rel, {"path": rel, "kind": kind, "origin": origin, "size": st.st_size, "modified": st.st_mtime}
        )

    for kind, d, suffixes in (
        ("report", root / ".bosun" / "incidents", (".md", ".txt")),
        ("output", root / ".bosun" / "outputs", (".md", ".txt")),
        ("reconciliation", root / ".bosun" / "reconciliations", (".json",)),
    ):
        if d.is_dir():
            for f in d.iterdir():
                if f.is_file() and f.suffix in suffixes:
                    add(f, kind, "bosun")
    audit = ctl.rt.audit
    if audit is not None:
        for r in audit.entries(limit=1000):
            path = (r.get("input") or {}).get("path") if r["tool"] in ("write_file", "edit_file") else None
            if (
                isinstance(path, str)
                and not r["is_error"]
                and r["decision"] in ("allowed", "approved", "approved_always")
            ):
                p = (root / path).resolve()
                if is_within(p, root.resolve()) and p.is_file():
                    add(p, "file", "agent")
    items = sorted(found.values(), key=lambda a: -a["modified"])
    return {"items": items[:300]}


# ---------------------------------------------------------------------------- context, environment, connectors


def context(ctl: WebController) -> dict[str, Any]:
    ctx = ctl.agent.context
    budget, used = ctx.budget(), ctx.estimated_tokens()
    c = ctl.rt.settings.context
    pack_tools = set(ctl.rt.pack.spec.tools) if ctl.rt.pack else set()
    tools = []
    for t in ctl.agent.tools:
        group = "mcp" if t.name.startswith("mcp__") else "pack" if t.name in pack_tools else "system"
        kind = "read-only" if t.read_only else ("edits files" if t.edits_files else "acts")
        tools.append(
            {
                "name": t.name,
                "group": group,
                "kind": kind,
                "description": t.description.strip().split("\n")[0][:200],
            }
        )
    for st in ctl.agent.server_tools:
        tools.append(
            {
                "name": st["name"],
                "group": "server",
                "kind": "read-only",
                "description": "Runs on the provider's servers.",
            }
        )
    return {
        "used": used,
        "budget": budget,
        "window": ctx.spec.context_window,
        "breakdown": ctx.breakdown(),
        "compact_at": c.compact_at,
        "compaction": ctx.mode(),
        "messages": len(ctl.session.window()),
        "tools": tools,
        "templates": [
            {"name": n, "description": t.description, "origin": t.origin}
            for n, t in sorted(prompt_templates(ctl.rt.root, ctl.rt.pack).items())
        ],
        "runbooks": [
            {"name": r.name, "title": r.title, "source": r.source}
            for r in [*(ctl.rt.pack.runbooks if ctl.rt.pack else []), *project_runbooks(ctl.rt.root)]
        ],
    }


def environment(ctl: WebController) -> dict[str, Any]:
    rt = ctl.rt
    s = rt.services
    kb = s.knowledge.stats() if s.knowledge is not None else None
    return {
        "project": str(rt.root),
        "cwd": str(ctl.agent.shared.get("cwd", rt.root)),
        "git": rt.git,
        "trust": trust.trust_state(rt.root),
        "ignored_config": [str(p.relative_to(rt.root)) for p in rt.ignored_config],
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": platform.python_version(),
        "bosun": bosun.__version__,
        "model": ctl.session.model,
        "provider": route(ctl.session.model, rt.settings).provider.label,
        "pack": rt.pack.summary() if rt.pack else None,
        "redaction": rt.redactor.names,
        "knowledge": kb,
        "sql": s.sql.names() if s.sql is not None else [],
        "memory": s.memory is not None,
        "state_dir": str(bosun_home()),
    }


def connectors(ctl: WebController) -> dict[str, Any]:
    s = ctl.rt.services
    mcp = s.mcp.status() if s.mcp is not None else []
    return {
        "mcp": mcp,
        "sql": s.sql.names() if s.sql is not None else [],
        "knowledge": s.knowledge.stats() if s.knowledge is not None else None,
        "trusted": trust.is_trusted(ctl.rt.root),
        "mcp_files": [p for p in (".mcp.json", ".bosun/mcp.json") if (ctl.rt.root / p).is_file()],
    }


# ---------------------------------------------------------------------------- sub-agents, incident, audit


def subagents(ctl: WebController) -> dict[str, Any]:
    known: dict[str, Any] = ctl.session.state.get("subagents") or {}
    rows = ctl.rt.db.query(
        "SELECT s.id, s.created_at, s.state_json, (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS n"
        " FROM sessions s WHERE s.parent_id=? ORDER BY s.created_at",
        (ctl.session.id,),
    )
    out = []
    for r in rows:
        meta = known.get(r["id"]) or {}
        out.append(
            {
                "id": r["id"],
                "description": meta.get("description") or "sub-agent",
                "call_id": meta.get("call_id"),
                "started": r["created_at"],
                "messages": r["n"],
            }
        )
    return {"items": out}


def subagent(ctl: WebController, sid: str) -> dict[str, Any]:
    from bosun.web.controller import transcript_events

    if not isinstance(sid, str) or len(sid) > 64:
        raise ValueError("invalid id")
    child = ctl.rt.store.load(sid)
    if child.parent_id != ctl.session.id:
        raise SessionNotFound("that sub-agent did not run in this chat")
    return {"id": sid, "events": transcript_events(child, ctl.rt)}


def incident(ctl: WebController) -> dict[str, Any]:
    return {"incident": ctl.session.state.get("incident")}


def incident_export(ctl: WebController) -> dict[str, Any]:
    from bosun.tools.incident import export_postmortem

    inc = ctl.session.state.get("incident")
    if inc is None:
        raise ValueError("this chat has no incident")
    path = export_postmortem(ctl.rt.root, inc)
    return {"path": _rel(ctl, path)}


def audit(ctl: WebController, scope: str = "chat", limit: int = 200) -> dict[str, Any]:
    log = ctl.rt.audit
    if log is None:
        return {"items": []}
    ids = None if scope == "project" else [ctl.session.id, *[r["id"] for r in subagents(ctl)["items"]]]
    return {"items": log.entries(session_ids=ids, limit=max(1, min(int(limit), 500)))}


# ---------------------------------------------------------------------------- settings


def settings(ctl: WebController) -> dict[str, Any]:
    rt = ctl.rt
    personal = bosun_home() / "AGENTS.md"
    from bosun.core.prompts import INSTRUCTION_FILES

    packs, problems = available_packs(rt.root, trusted=trust.is_trusted(rt.root))
    keys = []
    for p in profiles(rt.settings).values():
        found = rt.credentials.first(p.key_envs) if p.key_envs else None
        keys.append(
            {
                "provider": p.name,
                "label": p.label,
                "needs_key": bool(p.key_envs),
                "env": found[0] if found else (p.key_envs[0] if p.key_envs else None),
                "value": mask(found[1]) if found else None,
                "source": rt.credentials.source(found[0]) if found else None,
                "default_model": p.default_model,
            }
        )
    grants = granted_rules(rt.root)
    rules = rt.permissions.rules_summary()
    box = rt.sandbox_status()
    chosen = projects.get(rt.root)
    return {
        "instructions": {
            "personal": personal.read_text(encoding="utf-8", errors="replace") if personal.is_file() else "",
            "personal_path": str(personal),
            "project_files": [n for n in INSTRUCTION_FILES if (rt.root / n).is_file()],
        },
        "models": {"default": rt.settings.model.name, "current": ctl.session.model, "keys": keys},
        "permissions": {
            "mode": ctl.agent.mode,
            "allow": [{"rule": r, "granted": r in grants} for r in rules["allow"]],
            "deny": [{"rule": r} for r in rules["deny"]],
            "persist": rt.permissions.persist,
            "protect_secrets": rt.settings.permissions.protect_secrets,
        },
        "packs": {
            "active": rt.pack.name if rt.pack else None,
            "chosen": chosen.pack if chosen else None,
            "available": [p.summary() for p in packs.values()],
            "problems": [{"name": p.name, "origin": p.origin, "error": p.error} for p in problems],
        },
        "trust": trust.trust_state(rt.root),
        "sandbox": {"mode": box.mode, "active": box.active, "summary": box.describe()},
    }


def save_instructions(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if len(text) > MAX_INSTRUCTIONS:
        raise ValueError(f"instructions are limited to {MAX_INSTRUCTIONS:,} characters")
    f = bosun_home() / "AGENTS.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    if not text.strip():
        f.unlink(missing_ok=True)
        return {"saved": False}
    tmp = f.with_name(f".AGENTS.{os.getpid()}.tmp")
    tmp.write_text(text.rstrip() + "\n", encoding="utf-8")
    tmp.replace(f)
    return {"saved": True}


def revoke(ctl: WebController, rule: str) -> dict[str, Any]:
    if not revoke_allow_rule(ctl.rt.root, rule):
        raise ValueError("only rules you granted with 'Always allow' can be removed here")
    perms = ctl.rt.permissions
    # One copy only: the grant. The same rule written in a config file is a separate source and stays.
    for i in range(len(perms.allow) - 1, -1, -1):
        if perms.allow[i].raw == rule:
            del perms.allow[i]
            break
    return {"revoked": rule}


def usage(ctl: WebController, days: int = 30) -> dict[str, Any]:
    """Spend in this project: per day, per model and per chat (sub-agents counted with their chat)."""
    days = max(1, min(int(days), 365))
    since = time.time() - days * 86400
    db, project = ctl.rt.db, str(ctl.rt.root)
    base = (
        " FROM usage_log u JOIN sessions s ON s.id = u.session_id"
        " LEFT JOIN sessions p ON p.id = s.parent_id"
        " WHERE COALESCE(p.project, s.project) = ? AND u.ts >= ?"
    )
    sums = (
        "COUNT(*) AS calls, SUM(u.input_tokens) AS input, SUM(u.output_tokens) AS output,"
        " SUM(u.cache_read) AS cache_read, SUM(u.cache_write) AS cache_write, SUM(u.cost_usd) AS cost"
    )
    params = (project, since)
    total = db.one(f"SELECT {sums}{base}", params)
    by_day = db.query(
        f"SELECT date(u.ts, 'unixepoch', 'localtime') AS day, {sums}{base} GROUP BY day ORDER BY day", params
    )
    by_model = db.query(f"SELECT u.model AS model, {sums}{base} GROUP BY u.model ORDER BY cost DESC", params)
    by_chat = db.query(
        f"SELECT COALESCE(p.id, s.id) AS chat, MAX(COALESCE(p.title, s.title)) AS title, {sums}{base}"
        " GROUP BY chat ORDER BY cost DESC LIMIT 20",
        params,
    )
    clean = lambda r: {k: (r[k] or 0) for k in r.keys()}  # noqa: E731
    return {
        "days": days,
        "total": clean(total) if total is not None else {},
        "by_day": [clean(r) for r in by_day],
        "by_model": [clean(r) for r in by_model],
        "by_chat": [clean(r) for r in by_chat],
        "ceilings": [
            {"scope": sc, "spent": round(spent, 4), "limit": limit}
            for sc, spent, limit in ctl.rt.spend.summary(ctl.session)
        ],
    }


async def memories(ctl: WebController, query: str = "") -> dict[str, Any]:
    mem = ctl.rt.services.memory
    if mem is None:
        return {"enabled": False, "items": []}
    if query.strip():
        found = [m for m, _ in await mem.search(query.strip()[:500], 50)]
    else:
        found = mem.list(limit=500)
    keep = ("id", "scope", "kind", "content", "importance", "pinned", "created_at", "updated_at", "use_count")
    return {"enabled": True, "items": [{k: getattr(m, k) for k in keep} for m in found]}


async def memory_add(ctl: WebController, text: str, scope: str) -> dict[str, Any]:
    mem = ctl.rt.services.memory
    if mem is None:
        raise ValueError("long-term memory is off")
    if scope not in ("project", "user"):
        raise ValueError("scope is project or user")
    mid, created = await mem.add(
        text.strip()[:2000], kind="preference" if scope == "user" else "fact", scope=scope, importance=4
    )
    return {"id": mid, "created": created}


def resolve_reconciliation(
    ctl: WebController, report: str, left: list[str], right: list[str], note: str
) -> dict[str, Any]:
    """You match rows a reconciliation left open (bosun.tools.reconcile.resolve). The reason is redacted like
    anything bosun saves; the decision goes to the audit trail as yours."""
    from bosun.reconcile import ReconcileError
    from bosun.tools.reconcile import resolve

    redactor = ctl.rt.redactor
    if redactor:
        note = redactor.text(note)[0]
    try:
        shown, record = resolve(ctl.rt.root, report, left, right, note)
    except ReconcileError as e:
        raise ValueError(str(e)) from None
    if ctl.rt.audit is not None:
        rows = f"{record['left_rows']} = {record['right_rows']}"
        ctl.rt.audit.record(
            ctl.session.id,
            {
                "tool": "reconcile",
                "label": f"manual match {rows}",
                "input": record,
                "decision": "by_user",
                "reason": "matched by hand in the web UI",
                "summary": f"{record['amount']} {record['currency']}: {record['note'][:120]}".strip(),
            },
        )
    return {"display": shown, "decision": record}


def revoke_reconciliation(ctl: WebController, report: str, decision_id: str) -> dict[str, Any]:
    """You undo a match made by hand; recorded, and in the audit trail as yours."""
    from bosun.reconcile import ReconcileError
    from bosun.tools.reconcile import revoke

    try:
        shown, record = revoke(ctl.rt.root, report, decision_id)
    except ReconcileError as e:
        raise ValueError(str(e)) from None
    if ctl.rt.audit is not None:
        ctl.rt.audit.record(
            ctl.session.id,
            {
                "tool": "reconcile",
                "label": f"undo manual match {decision_id}",
                "input": record,
                "decision": "by_user",
                "reason": "undone by hand in the web UI",
                "summary": f"match {decision_id} undone",
            },
        )
    return {"display": shown, "decision": record}


def reconciliation_page(
    ctl: WebController, report: str, name: str, offset: int, limit: int
) -> dict[str, Any]:
    """One page of one list of a saved report (bosun.tools.reconcile.page)."""
    from bosun.reconcile import ReconcileError
    from bosun.tools.reconcile import page

    try:
        got = page(ctl.rt.root, report, name, offset, limit)
    except ReconcileError as e:
        raise ValueError(str(e)) from None
    if got is None:
        raise ValueError(f"{report} is not a reconciliation report of this project")
    return got


def memory_delete(ctl: WebController, mid: Any) -> dict[str, Any]:
    mem = ctl.rt.services.memory
    if mem is None or isinstance(mid, bool) or not isinstance(mid, int):
        raise ValueError("no such memory")
    if not mem.delete(mid):
        raise ValueError("no such memory")
    return {"deleted": mid}
