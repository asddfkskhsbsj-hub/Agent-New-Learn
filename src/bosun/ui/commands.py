"""Slash commands. Custom commands: Markdown files in .bosun/commands/ or ~/.bosun/commands/."""

from __future__ import annotations

import asyncio
import platform
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.table import Table
from rich.text import Text

import bosun
from bosun.config import config_files
from bosun.core.session import SessionNotFound, transcript_markdown
from bosun.models import CATALOG, get_model
from bosun.paths import display_path, state_db_path
from bosun.providers import route
from bosun.templates import Template, prompt_templates
from bosun.ui.render import fmt_tokens
from bosun.ui.theme import MODE_LABEL, TODO_GLYPH

if TYPE_CHECKING:
    from bosun.ui.app import BosunApp

Handler = Callable[["BosunApp", str], Awaitable[bool | None]]
Completer = Callable[["BosunApp", str], list[tuple[str, str]]]


@dataclass
class Command:
    name: str
    description: str
    handler: Handler
    complete: Completer | None = None
    hidden: bool = False


INIT_PROMPT = """Analyze this repository and create or update AGENTS.md at the project root so future AI agents \
can work here effectively. Include: a short overview; exact commands to install, build, test and lint; code style \
and conventions actually used here; a map of the key directories and what lives in them; and non-obvious gotchas. \
Keep it concrete and under ~150 lines; no generic advice. If AGENTS.md, CLAUDE.md or BOSUN.md already exists, \
improve it instead of duplicating it."""


def _kv(table: Table, key: str, value: Any, style: str = "") -> None:
    table.add_row(Text(key, style="muted"), Text(str(value), style=style))


# ---------------------------------------------------------------- handlers


async def cmd_help(app: BosunApp, arg: str) -> None:
    t = Table.grid(padding=(0, 2))
    t.add_column(style="accent")
    t.add_column()
    for name, c in sorted(app.commands.items()):
        if not c.hidden:
            t.add_row(f"/{name}", c.description)
    app.console.print(t)
    app.console.print(
        Text(
            "\nShortcuts: enter send · alt+enter or \\ newline · @path attach a file · !cmd run a shell command · "
            "#note save a memory · shift+tab cycle permission modes · esc interrupt · ctrl+c twice exit",
            style="dim",
        )
    )


async def cmd_clear(app: BosunApp, arg: str) -> None:
    app.rt._spawn(app.rt.extract_memories(app.session))
    app.new_session()
    app.console.clear()
    app.banner()


async def cmd_compact(app: BosunApp, arg: str) -> None:
    await app.run_turn(app.agent.compact(arg or None))


async def cmd_context(app: BosunApp, arg: str) -> None:
    ctx = app.agent.context
    used, budget = ctx.estimated_tokens(), ctx.budget()
    pct = used / max(1, budget)
    cells = 30
    filled = min(cells, round(pct * cells))
    bar = Text("▰" * filled, style="accent") + Text("▱" * (cells - filled), style="dim")
    app.console.print(
        Text("Context  ") + bar + Text(f"  {fmt_tokens(used)} / {fmt_tokens(budget)} tokens ({pct:.0%})")
    )
    for k, v in ctx.breakdown().items():
        app.console.print(Text(f"  {k:<14}{fmt_tokens(v):>8}", style="muted"))
    c = app.rt.settings.context
    editing = ctx.editing_config() if ctx.spec.context_editing else None
    clearing = (
        f"from {fmt_tokens(editing['edits'][0]['trigger']['value'])}"
        if editing
        else ("off" if c.clear_tool_results is False else "not supported by this provider")
    )
    app.console.print(
        Text(
            f"  auto-compact at {c.compact_at:.0%} ({ctx.mode()} mode) · server-side tool-result clearing {clearing}",
            style="dim",
        )
    )
    exact = await app.rt.provider.count_tokens(app.agent.request())
    if exact:
        app.console.print(Text(f"  exact count from the API: {exact:,} input tokens", style="dim"))


async def cmd_cost(app: BosunApp, arg: str) -> None:
    t = app.session.totals()
    prompt_total = t.input_tokens + t.cache_read + t.cache_write
    hit = t.cache_read / prompt_total if prompt_total else 0.0
    app.console.print(Text(f"Session cost  ${t.cost_usd:.4f}", style="bold"))
    app.console.print(
        Text(
            f"  input {fmt_tokens(t.input_tokens)} · output {fmt_tokens(t.output_tokens)} · cache read "
            f"{fmt_tokens(t.cache_read)} · cache write {fmt_tokens(t.cache_write)} · cache hit rate {hit:.0%}",
            style="muted",
        )
    )
    rows = app.rt.store.usage_breakdown(app.session.id)
    if rows:
        table = Table(box=None, padding=(0, 2), show_header=True, header_style="dim")
        for col in ("model", "purpose", "calls", "input", "output", "cache read", "cost", "avg latency"):
            table.add_column(col, justify="right" if col not in ("model", "purpose") else "left")
        for r in rows:
            table.add_row(
                r["model"],
                r["purpose"],
                str(r["calls"]),
                fmt_tokens(r["input"] or 0),
                fmt_tokens(r["output"] or 0),
                fmt_tokens(r["cache_read"] or 0),
                f"${(r['cost'] or 0):.4f}",
                f"{(r['latency'] or 0) / 1000:.1f}s",
            )
        app.console.print(table)


async def cmd_model(app: BosunApp, arg: str) -> None:
    if not arg:
        spec = get_model(app.session.model)
        price = f"${spec.price_in}/${spec.price_out} per MTok" if spec.priced else "price unknown"
        app.console.print(
            f"Model: [accent]{app.session.model}[/] ({route(app.session.model, app.rt.settings).provider.label})"
            f" · effort {app.agent.current_effort} · {fmt_tokens(spec.context_window)} context · {price}"
        )
        return
    if (refusal := app.rt.model_refusal(arg)) is not None:
        app.console.print(Text(refusal, style="err"))
        return
    old, new = route(app.session.model, app.rt.settings).provider, route(arg, app.rt.settings).provider
    if not get_model(arg).known:
        app.console.print(
            Text(
                f"Note: {arg} is not in the catalog; using {new.label}'s conservative defaults.", style="warn"
            )
        )
    from bosun.llm.anthropic_provider import server_tool_definitions

    app.agent.set_model(arg, server_tools=server_tool_definitions(app.rt.settings, get_model(arg)))
    note = "Switching models resets the prompt cache."
    if old.name != new.name:
        note += (
            f" Provider changed ({old.label} → {new.label}): earlier reasoning from {old.label} is not sent."
        )
    app.console.print(Text(f"Switched to {arg} ({new.label}). {note}", style="muted"))
    for warning in _key_warnings(app, arg):
        app.console.print(Text(f"⚠ {warning}", style="warn"))


async def cmd_effort(app: BosunApp, arg: str) -> None:
    if not arg:
        app.console.print(
            f"Effort: [accent]{app.agent.current_effort}[/] (low · medium · high · xhigh · max)"
        )
        return
    if arg not in ("low", "medium", "high", "xhigh", "max"):
        app.console.print(Text("Effort must be one of low, medium, high, xhigh, max.", style="err"))
        return
    eff = app.agent.set_effort(arg)
    app.console.print(Text(f"Effort set to {eff} (applies from your next message).", style="muted"))


async def cmd_mode(app: BosunApp, arg: str) -> None:
    if not arg:
        app.console.print(f"Permission mode: [accent]{app.agent.mode}[/]")
        return
    if arg not in ("default", "accept-edits", "plan", "bypass"):
        app.console.print(Text("Mode must be one of default, accept-edits, plan, bypass.", style="err"))
        return
    app.agent.set_mode(arg)
    app.console.print(
        Text(MODE_LABEL.get(arg) or "default mode", style=f"mode.{arg}" if arg != "default" else "muted")
    )


async def cmd_permissions(app: BosunApp, arg: str) -> None:
    rules = app.rt.permissions.rules_summary()
    app.console.print(f"Mode: [accent]{app.agent.mode}[/]")
    for kind in ("allow", "deny"):
        app.console.print(Text(f"{kind}:", style="bold"))
        for r in rules[kind] or ["(none)"]:
            app.console.print(Text(f"  {r}", style="muted"))
    app.console.print(
        Text(
            "Edit rules in .bosun/config.toml ([permissions] allow/deny); grants made with "
            "'don't ask again' live in .bosun/permissions.local.json"
            + ("." if app.rt.permissions.persist else " (in an untrusted project, for this session only)."),
            style="dim",
        )
    )


async def cmd_spend(app: BosunApp, arg: str) -> None:
    """/spend: what has been spent against each ceiling; /spend [session|day|month] <usd|off> sets one for
    this run (your config file keeps the lasting value)."""
    from bosun import spend

    words = arg.split()
    if words:
        scope = words[0] if words[0] in spend.SCOPES else "session"
        value = words[-1] if len(words) == (2 if words[0] in spend.SCOPES else 1) else None
        try:
            amount = None if value == "off" else float(value or "")
            if amount is not None and not amount > 0:
                raise ValueError
        except ValueError:
            app.console.print(Text("Usage: /spend [session|day|month] <dollars|off>", style="err"))
            return
        setattr(app.rt.settings.spend, spend.KEYS[scope], amount)  # type: ignore[index]
        label = spend.LABELS[scope]  # type: ignore[index]
        done = f"Spend ceiling {label}: " + ("none" if amount is None else f"${amount:.2f}") + " (this run)."
        app.console.print(Text(done, style="accent"))
    t = Table.grid(padding=(0, 2))
    t.add_column()
    t.add_column(justify="right")
    t.add_column()
    for scope, spent, limit in app.rt.spend.summary(app.session):
        cap = f"of ${limit:.2f}" if limit is not None else "no ceiling"
        style = "warn" if limit is not None and spent >= spend.WARN_AT * limit else ""
        t.add_row(Text(scope, style="muted"), Text(f"${spent:.2f}", style=style), Text(cap, style="dim"))
    app.console.print(t)
    app.console.print(
        Text(
            "Lasting ceilings: [spend] session_usd, daily_usd, monthly_usd in ~/.bosun/config.toml "
            "(bosun --max-cost sets one session's). Calls to models with no known price count as $0.",
            style="dim",
        )
    )


async def cmd_sandbox(app: BosunApp, arg: str) -> None:
    from bosun import sandbox

    rt = app.rt
    box = rt.sandbox_status()
    style = "warn" if box.broken else ("accent" if box.active else "muted")
    app.console.print(Text.assemble(("Sandbox: ", ""), (box.describe(), style)))
    if box.active and box.backend is not None:
        pol = await asyncio.to_thread(sandbox.policy, rt.settings, rt.root, backend=box.backend)
        t = Table.grid(padding=(0, 2))
        t.add_column()
        t.add_column()
        here = rt.root.resolve()
        places = ["the project" if p == here else display_path(p, rt.root) for p in pol.writable]
        _kv(t, "writes", ", ".join([*places, "temporary files"]))
        _kv(t, "read-only", ", ".join(display_path(p, rt.root) for p in pol.protected) or "(none)")
        _kv(t, "hidden", ", ".join(display_path(p, rt.root) for p in pol.hidden) or "(none)")
        if pol.sockets:
            _kv(t, "sockets", f"{len(pol.sockets)} under /run masked")
        net = (
            "allowed"
            if pol.network
            else "only " + ", ".join(pol.allowed_hosts) + " (through bosun's proxy)"
            if pol.allowed_hosts
            else "none"
        )
        _kv(t, "network", net)
        app.console.print(t)
    app.console.print(
        Text(
            "Set it in ~/.bosun/config.toml ([sandbox] mode, network, allowed_hosts, auto_allow, writable, "
            "hidden) or with "
            "bosun --sandbox; a project's own config can't. Your own ! commands never run in it.",
            style="dim",
        )
    )


async def cmd_tools(app: BosunApp, arg: str) -> None:
    t = Table(box=None, padding=(0, 2), header_style="dim", expand=True)
    t.add_column("tool", no_wrap=True, min_width=14)
    t.add_column("kind", style="muted", no_wrap=True, min_width=12)
    t.add_column("description", style="dim", overflow="ellipsis", no_wrap=True, ratio=1)
    for tool in app.agent.tools:
        kind = "read-only" if tool.read_only else ("edits files" if tool.edits_files else "side effects")
        t.add_row(
            Text(tool.name), Text(kind), Text(tool.description.splitlines()[0])
        )  # Text: no markup parsing
    if get_model(app.session.model).web_tools:
        for st in app.agent.server_tools:
            t.add_row(
                Text(st["name"]), Text("server-side"), Text("Runs on Anthropic's servers; results are cited.")
            )
    app.console.print(t)


async def cmd_pack(app: BosunApp, arg: str) -> None:
    from bosun.packs import available_packs
    from bosun.trust import is_trusted

    packs, problems = available_packs(app.rt.root, trusted=is_trusted(app.rt.root))
    active = app.rt.pack.name if app.rt.pack else None
    for name, pk in packs.items():
        mark = "●" if name == active else "○"
        app.console.print(
            Text(f"  {mark} ", style="accent" if name == active else "dim")
            + Text(name, style="bold" if name == active else "")
            + Text(f"  {pk.spec.title} ({pk.origin})", style="muted")
        )
    for pr in problems:
        app.console.print(Text(f"  ✖ {pr.name} ({pr.origin}): {pr.error}", style="err"))
    app.console.print(
        Text(
            '  Start bosun with --pack NAME (or set pack = "NAME" in config, or choose it in bosun web) '
            "to use another; the pack shapes new sessions.",
            style="dim",
        )
    )


async def cmd_incident(app: BosunApp, arg: str) -> None:
    from bosun.tools.incident import board_text, export_postmortem

    inc = app.session.state.get("incident")
    if inc is None:
        app.console.print(
            Text("No incident in this session (the ops pack's agent opens one).", style="muted")
        )
        return
    if arg.strip() == "export":
        path = export_postmortem(app.rt.root, inc)
        app.console.print(Text(f"Postmortem written to {path}", style="muted"))
        return
    app.console.print(Text(board_text(inc)))
    app.console.print(Text("  /incident export writes the postmortem", style="dim"))


async def cmd_audit(app: BosunApp, arg: str) -> None:
    audit = app.rt.audit
    rows = (
        audit.entries(session_ids=[app.session.id], limit=int(arg) if arg.strip().isdigit() else 30)
        if audit
        else []
    )
    if not rows:
        app.console.print(Text("No tool calls recorded in this session yet.", style="muted"))
        return
    t = Table(box=None, padding=(0, 2), header_style="dim", expand=True)
    for col in ("time", "decision", "call", "result"):
        t.add_column(col, no_wrap=col != "call", overflow="ellipsis", ratio=1 if col == "call" else None)
    style = {
        "denied": "err",
        "denied_by_user": "warn",
        "blocked": "err",
        "needs_approval": "warn",
        "invalid": "err",
    }
    for r in reversed(rows):
        t.add_row(
            Text(time.strftime("%H:%M:%S", time.localtime(r["ts"])), style="dim"),
            Text(r["decision"], style=style.get(r["decision"], "muted")),
            Text(r["label"] or r["tool"]),
            Text(r["summary"] or "", style="err" if r["is_error"] else "dim"),
        )
    app.console.print(t)


async def cmd_mcp(app: BosunApp, arg: str) -> None:
    mcp = app.rt.services.mcp
    if mcp is None:
        app.console.print(
            Text(
                "No MCP servers configured. Add them to .mcp.json or ~/.bosun/mcp.json "
                '(format: {"mcpServers": {...}}).',
                style="muted",
            )
        )
        return
    for s in mcp.status():
        style = {"connected": "ok", "failed": "err"}.get(s["state"], "muted")
        line = (
            Text(f"  {s['name']:<16}", style="bold")
            + Text(f"{s['state']:<10}", style=style)
            + Text(f"{s['tools']} tools · {s['transport']}", style="muted")
        )
        if s["error"]:
            line.append(f"  {s['error']}", style="dim")
        app.console.print(line)


async def cmd_memory(app: BosunApp, arg: str) -> None:
    mem = app.rt.services.memory
    if mem is None:
        app.console.print(Text("Long-term memory is disabled ([memory] enabled = false).", style="muted"))
        return
    sub, _, rest = arg.partition(" ")
    sub = sub or "list"
    if sub == "list":
        items = mem.list(limit=60)
        if not items:
            app.console.print(
                Text(
                    "No memories yet. Save one with '# your note', or let Bosun learn as you work.",
                    style="muted",
                )
            )
        for m in items:
            app.console.print(
                Text(f"  #{m.id:<4}", style="muted")
                + Text(f"{m.scope}/{m.kind:<10} ", style="dim")
                + Text(m.content)
                + Text(f"  ★{m.importance}" + (" 📌" if m.pinned else ""), style="dim")
            )
    elif sub == "search":
        for m, score in await mem.search(rest, 10):
            app.console.print(Text(f"  {score:.2f} ", style="dim") + Text(m.render()))
    elif sub == "add" and rest:
        try:
            mid, created = await mem.add(rest, scope="project")
        except ValueError as e:
            app.console.print(Text(f"Not saved: {e}", style="err"))
            return
        app.console.print(Text(f"{'Saved' if created else 'Merged into'} memory #{mid}.", style="muted"))
    elif sub in ("forget", "delete") and rest.strip().lstrip("#").isdigit():
        ok = mem.delete(int(rest.strip().lstrip("#")))
        app.console.print(Text("Deleted." if ok else "Not found.", style="muted"))
    elif sub in ("pin", "unpin") and rest.strip().lstrip("#").isdigit():
        ok = mem.update(int(rest.strip().lstrip("#")), pinned=sub == "pin")
        app.console.print(
            Text(
                ("Pinned (included in future system prompts)." if sub == "pin" else "Unpinned.")
                if ok
                else "Not found.",
                style="muted",
            )
        )
    elif sub == "extract":
        with app.console.status("Reviewing the conversation for durable memories…"):
            changes = await app.rt.extract_memories(app.session)
        for c in changes or ["(nothing new worth remembering)"]:
            app.console.print(Text(f"  {c}", style="muted"))
    else:
        app.console.print(
            Text(
                "Usage: /memory [list | search <query> | add <text> | forget <id> | pin <id> | "
                "unpin <id> | extract]",
                style="muted",
            )
        )


async def cmd_index(app: BosunApp, arg: str) -> None:
    kb = app.rt.services.knowledge
    if kb is None:
        app.console.print(
            Text(
                'No knowledge base configured. Set [rag] paths = ["docs"] in .bosun/config.toml, '
                "then restart.",
                style="muted",
            )
        )
        return
    force = "--force" in arg.split()
    paths = [a for a in arg.split() if a != "--force"] or None
    status = app.console.status("Indexing…")
    status.start()
    try:
        rep = await kb.index(
            paths, force=force, progress=lambda p, i, n: status.update(f"Indexing {i}/{n} {p}")
        )
    finally:
        status.stop()
    st = kb.stats()
    app.console.print(
        Text(
            f"Indexed: +{rep.added} new, {rep.updated} updated, {rep.removed} removed, "
            f"{rep.unchanged} unchanged · {rep.chunks} chunks · {rep.embedded} embedded · "
            f"{rep.seconds:.1f}s",
            style="muted",
        )
    )
    app.console.print(
        Text(
            f"Knowledge base: {st['documents']} documents, {st['chunks']} chunks · embeddings: "
            f"{st['embeddings']}",
            style="dim",
        )
    )
    for e in rep.errors[:10]:
        app.console.print(Text(f"  ✖ {e}", style="err"))


async def cmd_kb(app: BosunApp, arg: str) -> None:
    kb = app.rt.services.knowledge
    if kb is None or not arg:
        app.console.print(Text("Usage: /kb <query> (requires a configured knowledge base)", style="muted"))
        return
    for h in await kb.search(arg, 6):
        app.console.print(
            Text(f"{h.score:.3f} ", style="dim")
            + Text(h.source, style="accent")
            + Text(f"  {h.heading}", style="muted")
        )
        app.console.print(Text("   " + " ".join(h.text.split())[:240], style="dim"))


async def cmd_sql(app: BosunApp, arg: str) -> None:
    sql = app.rt.services.sql
    if sql is None:
        app.console.print(
            Text('No SQL connections. Add [sql.connections.<name>] url = "..." to the config.', style="muted")
        )
        return
    for line in sql.describe():
        app.console.print(Text(line, style="muted"))


async def cmd_sessions(app: BosunApp, arg: str) -> None:
    rows = app.rt.store.list(str(app.rt.root), limit=20)
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated_at"]))
        cur = " ← current" if r["id"] == app.session.id else ""
        app.console.print(
            Text(f"  {r['id']}  ", style="accent")
            + Text(f"{when}  {r['messages']:>4} msgs  ${r['cost']:.3f}  ", style="dim")
            + Text(r["title"])
            + Text(cur, style="ok")
        )
    if not rows:
        app.console.print(Text("No sessions yet.", style="muted"))


async def cmd_resume(app: BosunApp, arg: str) -> None:
    ref = arg.strip() or None
    if ref is None:
        from bosun.ui.select import select

        rows = [r for r in app.rt.store.list(str(app.rt.root), limit=12) if r["id"] != app.session.id]
        if not rows:
            app.console.print(Text("No other sessions in this project.", style="muted"))
            return
        i = await select([f"{r['title'][:60]}  ({r['messages']} msgs, {r['id']})" for r in rows])
        if i is None:
            return
        ref = rows[i]["id"]
    try:
        session = app.rt.load_session(ref)
    except SessionNotFound:
        app.console.print(Text(f"No session matches {ref!r}.", style="err"))
        return
    app.use_session(session)
    app.console.print(Text(f"Resumed {session.id} · {len(session.messages)} messages", style="muted"))
    app.replay_tail()


async def cmd_export(app: BosunApp, arg: str) -> None:
    path = Path(arg.strip() or f"bosun-session-{app.session.id}.md").expanduser()
    path.write_text(transcript_markdown(app.session), encoding="utf-8")
    app.console.print(Text(f"Exported transcript to {path}", style="muted"))


async def cmd_init(app: BosunApp, arg: str) -> None:
    await app.submit(INIT_PROMPT + (f"\n\nAdditional guidance: {arg}" if arg else ""), display=False)


async def cmd_todos(app: BosunApp, arg: str) -> None:
    todos = app.session.state.get("todos") or []
    if not todos:
        app.console.print(Text("No todos in this session.", style="muted"))
    for t in todos:
        app.console.print(Text(f"  {TODO_GLYPH.get(t.get('status', 'pending'), '☐')} {t.get('content')}"))


async def cmd_verbose(app: BosunApp, arg: str) -> None:
    app.verbose = not app.verbose
    app.console.print(Text(f"Verbose output {'on' if app.verbose else 'off'}.", style="muted"))


async def cmd_doctor(app: BosunApp, arg: str) -> None:
    await doctor_report(app.rt, app.console, app.session.model)


def _key_warnings(app: BosunApp, model: str) -> list[str]:
    return app.rt.key_warnings(model)[:1]  # the key problem only; file warnings were shown at startup


async def doctor_report(rt: Any, console: Any, model: str) -> None:
    import anthropic

    from bosun.credentials import mask

    t = Table.grid(padding=(0, 2))
    t.add_column()
    t.add_column()
    ok, bad = "✔", "✖"
    _kv(
        t,
        "bosun",
        f"{bosun.__version__} · python {platform.python_version()} · anthropic {anthropic.__version__}",
    )
    spec = get_model(model)
    provider = route(model, rt.settings).provider
    _kv(
        t,
        "model",
        f"{model} · {provider.label} · "
        + ("in catalog" if spec.known else "not in catalog: conservative defaults")
        + ("" if spec.priced else " · price unknown"),
    )
    status_fn = getattr(rt.provider, "all_key_status", None)
    current_ok = True
    for st in status_fn() if status_fn else []:
        if not st.profile.needs_key:
            continue
        mark = (
            f"{ok} {st.env} = {mask(st.value)} ({st.source})"
            if st.ok
            else f"{bad} {' or '.join(st.profile.key_envs)} not set"
        )
        if st.profile.name == provider.name:
            current_ok = st.ok
        style = "" if st.ok else ("warn" if st.profile.name == provider.name else "dim")
        _kv(t, f"key:{st.profile.name}", mark, style)
    creds = getattr(rt, "credentials", None)
    for path in creds.insecure_files() if creds is not None else []:
        _kv(t, "key file", f"{bad} {path} is readable by other users (chmod 600)", "warn")
    from bosun import trust
    from bosun.tools.fs import find_rg
    from bosun.tools.shell import find_bash, is_bash

    rg = find_rg(rt.root)
    _kv(t, "ripgrep", f"{ok} {rg}" if rg else f"{bad} not found (grep falls back to Python)")
    bash = find_bash(rt.settings.shell.shell, rt.root)
    if bash is None:
        _kv(t, "bash", f"{bad} not found: the bash tool can't run (Windows: install Git for Windows)", "err")
    elif not is_bash(bash):
        _kv(t, "bash", f"{bad} {bash} isn't bash: every shell command asks for approval", "warn")
    else:
        _kv(t, "bash", f"{ok} {bash}")
    box = rt.sandbox_status()
    if box.mode != "off":
        _kv(
            t,
            "sandbox",
            f"{ok} {box.describe()} ({box.detail})" if box.active else f"{bad} {box.describe()}",
            "" if box.active else ("err" if box.mode == "required" else "warn"),
        )
    ignored = trust.untrusted_files(rt.root)
    _kv(
        t,
        "project",
        f"{bad} not trusted: ignoring {', '.join(str(f.relative_to(rt.root)) for f in ignored)} (bosun trust)"
        if ignored
        else f"{ok} {'trusted' if trust.is_trusted(rt.root) else 'no project configuration of its own'}",
        "warn" if ignored else "",
    )
    _kv(t, "state db", f"{state_db_path()} ({state_db_path().stat().st_size // 1024} KB)")
    _kv(
        t,
        "config files",
        ", ".join(str(p) for p in config_files(rt.root) if p.exists()) or "(none; defaults)",
    )
    if rt.services.knowledge is not None:
        st = rt.services.knowledge.stats()
        _kv(t, "knowledge", f"{st['documents']} docs · {st['chunks']} chunks · {st['embeddings']}")
    if rt.services.sql is not None:
        for name in rt.services.sql.names():
            try:
                await asyncio.to_thread(
                    rt.services.sql.run_sync, name, "SELECT 1", max_rows=1, allow_write=False, timeout_s=5
                )
                _kv(t, f"sql:{name}", f"{ok} reachable")
            except Exception as e:
                _kv(t, f"sql:{name}", f"{bad} {type(e).__name__}: {str(e)[:80]}", "err")
    if rt.services.mcp is not None:
        for s in rt.services.mcp.status():
            _kv(
                t,
                f"mcp:{s['name']}",
                f"{s['state']} ({s['tools']} tools){' - ' + s['error'] if s['error'] else ''}",
            )
    features = getattr(rt.provider, "features", None)
    if features is not None and features.disabled:
        _kv(t, "disabled betas", ", ".join(f"{k} ({v[:60]})" for k, v in features.disabled.items()), "warn")
    if current_ok and provider.kind == "anthropic" and hasattr(rt.provider, "model_info"):
        info = await rt.provider.model_info(model)
        _kv(
            t,
            "api check",
            f"{ok} model reachable ({info.get('display_name', model)}, "
            f"{info.get('max_input_tokens', '?')} input tokens)"
            if info
            else f"{bad} could not reach the Models API",
            "" if info else "err",
        )
    console.print(t)


async def cmd_exit(app: BosunApp, arg: str) -> bool:
    return True


# ---------------------------------------------------------------- completers


def _models(app: BosunApp, arg: str) -> list[tuple[str, str]]:
    return [(m, f"{s.provider} · ${s.price_in}/${s.price_out} per MTok") for m, s in CATALOG.items()]


def _efforts(app: BosunApp, arg: str) -> list[tuple[str, str]]:
    return [(e, "") for e in ("low", "medium", "high", "xhigh", "max")]


def _modes(app: BosunApp, arg: str) -> list[tuple[str, str]]:
    return [
        (m, MODE_LABEL.get(m) or "ask before side effects")
        for m in ("default", "accept-edits", "plan", "bypass")
    ]


def _memory_subs(app: BosunApp, arg: str) -> list[tuple[str, str]]:
    return [(s, "") for s in ("list", "search ", "add ", "forget ", "pin ", "unpin ", "extract")]


def _sessions(app: BosunApp, arg: str) -> list[tuple[str, str]]:
    return [(r["id"], r["title"][:50]) for r in app.rt.store.list(str(app.rt.root), limit=15)]


def builtin_commands() -> dict[str, Command]:
    cmds = [
        Command("help", "Show commands and shortcuts", cmd_help),
        Command("clear", "Start a new conversation (memories are kept)", cmd_clear),
        Command(
            "compact",
            "Summarize the conversation to free context [focus]",
            cmd_compact,
            complete=lambda a, s: [],
        ),
        Command("context", "Show context window usage", cmd_context),
        Command("cost", "Show token usage and cost for this session", cmd_cost),
        Command(
            "spend", "Show spend against the ceilings, or set one [session|day|month] <usd|off>", cmd_spend
        ),
        Command("model", "Show or switch the model", cmd_model, complete=_models),
        Command("effort", "Show or set reasoning effort", cmd_effort, complete=_efforts),
        Command("mode", "Show or set the permission mode", cmd_mode, complete=_modes),
        Command("permissions", "List permission rules", cmd_permissions),
        Command("sandbox", "Show where the agent's commands run and what they can reach", cmd_sandbox),
        Command("tools", "List available tools", cmd_tools),
        Command("mcp", "Show MCP server status", cmd_mcp),
        Command("pack", "Show the domain pack and the others available", cmd_pack),
        Command(
            "incident",
            "Show the incident board [export]",
            cmd_incident,
            complete=lambda a, s: [("export", "write the postmortem")],
        ),
        Command("audit", "Tool calls of this session and how each was authorized [n]", cmd_audit),
        Command("memory", "Manage long-term memory", cmd_memory, complete=_memory_subs),
        Command("index", "Index the knowledge base [paths] [--force]", cmd_index, complete=lambda a, s: []),
        Command("kb", "Search the knowledge base directly", cmd_kb, complete=lambda a, s: []),
        Command("sql", "List SQL connections", cmd_sql),
        Command("sessions", "List recent sessions", cmd_sessions),
        Command("resume", "Resume an earlier session", cmd_resume, complete=_sessions),
        Command("export", "Export the transcript as Markdown [path]", cmd_export, complete=lambda a, s: []),
        Command("init", "Create or improve AGENTS.md for this project", cmd_init),
        Command("todos", "Show the current todo list", cmd_todos),
        Command("verbose", "Toggle verbose tool output", cmd_verbose),
        Command("doctor", "Check configuration and connectivity", cmd_doctor),
        Command("exit", "Exit bosun", cmd_exit),
        Command("quit", "Exit bosun", cmd_exit, hidden=True),
    ]
    return {c.name: c for c in cmds}


def custom_commands(root: Path, pack: Any = None) -> dict[str, Command]:
    """Prompt templates as commands (bosun.templates: project, then the pack's, then yours)."""
    out: dict[str, Command] = {}
    for name, t in prompt_templates(root, pack).items():

        async def run(app: BosunApp, arg: str, t: Template = t) -> None:
            await app.submit(t.fill(arg), display=False, check_mentions=t.checked)

        out[name] = Command(name, t.description, run, complete=lambda a, s: [])
    return out


def all_commands(root: Path, pack: Any = None) -> dict[str, Command]:
    cmds = builtin_commands()
    for name, c in custom_commands(root, pack).items():
        cmds.setdefault(name, c)
    return cmds
