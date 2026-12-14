"""Command-line entry point.

bosun                          interactive session in the current project
bosun "fix the failing test"   interactive, starting with a prompt
bosun -p "summarize this repo" headless: one turn, result on stdout
bosun -c / bosun -r [ID]        continue the latest / resume a session
bosun index [PATHS] [--force]  build or refresh the knowledge index
bosun keys [set|unset PROVIDER] show or store API keys (~/.bosun/.env, mode 600)
bosun trust [--remove]         let this project's own config (hooks, MCP servers, .env...) take effect
bosun web [--port N]           the same agent in your browser (local page, private link)
bosun eval [PACK...] [--live]  run domain packs' evaluation scenarios (scripted, or with a real model)
bosun sessions | memory | doctor | config
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from bosun import __version__
from bosun.config import ConfigError
from bosun.core.events import Notice, TurnEnded, event_to_json
from bosun.core.session import SessionNotFound
from bosun.llm.base import AuthError, Provider
from bosun.logging_setup import setup_logging
from bosun.paths import migrate_legacy_home

SUBCOMMANDS = {"index", "sessions", "memory", "doctor", "config", "keys", "trust"}  # (and "web")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bosun",
        description="A compact agent harness for Claude, OpenAI, Gemini, DeepSeek and other "
        "OpenAI-compatible models.",
    )
    p.add_argument("prompt", nargs="*", help="Initial prompt (interactive) or the task (with -p).")
    p.add_argument(
        "-p", "--print", dest="headless", action="store_true", help="Run one turn non-interactively."
    )
    p.add_argument("--output-format", choices=["text", "json", "stream-json"], default="text")
    p.add_argument(
        "-c", "--continue", dest="cont", action="store_true", help="Continue the most recent session."
    )
    p.add_argument("-r", "--resume", nargs="?", const="latest", metavar="ID", help="Resume a session by id.")
    p.add_argument(
        "-m",
        "--model",
        help="Model id, e.g. claude-opus-5-5, gpt-5.4-mini, gemini-3.8-flash, deepseek-flash, or "
        "provider/model for OpenRouter, Ollama and [providers.*] endpoints (default: model.name).",
    )
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument(
        "--pack",
        metavar="NAME",
        help='Domain pack for this run: ops, finance, healthcare, one of yours, or "none".',
    )
    p.add_argument("--permission-mode", choices=["default", "accept-edits", "plan", "bypass"])
    p.add_argument(
        "--allow", action="append", default=[], metavar="RULE", help='Allow rule, e.g. "bash(npm test:*)".'
    )
    p.add_argument("--deny", action="append", default=[], metavar="RULE", help="Deny rule.")
    p.add_argument(
        "--max-cost",
        type=float,
        metavar="USD",
        help="Stop once this session's model calls have cost this much (sets spend.session_usd).",
    )
    p.add_argument(
        "--sandbox",
        choices=["off", "on", "required"],
        help="Run the agent's commands in an OS sandbox (overrides sandbox.mode; see docs/GUIDE.md).",
    )
    p.add_argument("--max-turns", type=int, help="Max model calls per user message.")
    p.add_argument("--no-mcp", action="store_true", help="Don't start MCP servers.")
    p.add_argument("--cwd", type=Path, help="Run as if started in this directory.")
    p.add_argument("--debug", action="store_true", help="Verbose logging to ~/.bosun/logs/bosun.log.")
    p.add_argument("--version", action="version", version=f"bosun {__version__}")
    return p


def _overrides(a: argparse.Namespace) -> dict[str, Any]:
    o: dict[str, Any] = {}
    if a.model:
        o.setdefault("model", {})["name"] = a.model
    if a.effort:
        o.setdefault("model", {})["effort"] = a.effort
    if a.pack:
        o["pack"] = a.pack
    if a.permission_mode:
        o.setdefault("permissions", {})["mode"] = a.permission_mode
    if a.allow:
        o.setdefault("permissions", {})["allow"] = a.allow
    if a.deny:
        o.setdefault("permissions", {})["deny"] = a.deny
    if a.max_turns:
        o.setdefault("context", {})["max_turns"] = a.max_turns
    if getattr(a, "max_cost", None) is not None:
        o.setdefault("spend", {})["session_usd"] = a.max_cost
    if getattr(a, "sandbox", None):
        o.setdefault("sandbox", {})["mode"] = a.sandbox
    return o


def _test_provider() -> Provider | None:
    """BOSUN_FAKE_SCRIPT=path.json swaps in the scripted provider (used by the TUI smoke tests)."""
    script = os.environ.get("BOSUN_FAKE_SCRIPT")
    if not script:
        return None
    from bosun.llm.fake import FakeProvider

    return FakeProvider.from_json(script, delay=float(os.environ.get("BOSUN_FAKE_DELAY", "0.01")))


async def _runtime(a: argparse.Namespace, *, start_mcp: bool = True):  # type: ignore[no-untyped-def]
    from bosun.runtime import Runtime

    return await Runtime.create(
        cwd=a.cwd, overrides=_overrides(a), provider=_test_provider(), start_mcp=start_mcp and not a.no_mcp
    )


def _session(rt, a: argparse.Namespace):  # type: ignore[no-untyped-def]
    if a.resume or a.cont:
        return rt.load_session(None if a.cont else a.resume)
    return rt.new_session()


STDIN_GRACE_S = 3.0  # how long a pipe may stay silent before bosun stops waiting for it


def _read_piped_stdin(grace_s: float = STDIN_GRACE_S) -> str | None:
    """Read stdin only when something is actually being piped in.

    A non-TTY stdin that nobody writes to (CI runners, IDE tasks, agent sandboxes) would block
    ``read()`` forever, so bosun waits up to ``grace_s`` for the first byte, then reads to EOF (a slow
    producer such as a test run only has to start in time). Returns None when stdin is a pipe that
    stayed silent. Bytes are decoded as UTF-8 (``git diff`` output), else in the system's encoding.
    """
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        import stat

        from bosun import textio

        fd = sys.stdin.fileno()
        mode = os.fstat(fd).st_mode
        if stat.S_ISREG(mode):
            return textio.printable(textio.decode(sys.stdin.buffer.read()).text)
        if not stat.S_ISFIFO(mode):
            return ""
        if os.name != "nt":
            import select

            ready, _, _ = select.select([fd], [], [], grace_s)
            return textio.printable(textio.decode(sys.stdin.buffer.read()).text) if ready else None
        return _read_pipe_windows(fd, grace_s)
    except (OSError, ValueError):
        return ""


def _read_pipe_windows(fd: int, grace_s: float) -> str | None:
    """Windows can't select() on a pipe: a thread reads it, and bosun gives up if nothing arrives in time.

    The thread reads a duplicate of the descriptor with ``os.read``. A thread blocked inside
    ``sys.stdin.buffer`` would hold its lock, and CPython aborts at shutdown when it can't take it.
    """
    import threading

    from bosun import textio

    chunks: list[bytes] = []
    first = threading.Event()
    done = threading.Event()
    dup = os.dup(fd)

    def reader() -> None:
        try:
            while chunk := os.read(dup, 65536):
                chunks.append(chunk)
                first.set()
        except OSError:
            pass
        finally:
            first.set()
            done.set()
            with contextlib.suppress(OSError):
                os.close(dup)

    threading.Thread(target=reader, daemon=True, name="bosun-stdin").start()
    if not first.wait(grace_s):
        return None  # nobody is writing; the daemon thread is abandoned at exit
    done.wait()
    return textio.printable(textio.decode(b"".join(chunks)).text) if chunks else ""


def _configure_stdio() -> None:
    """Never crash on output the stream's encoding can't represent (a console code page, LANG=C).

    The encoding itself is left alone: Python already matches the console or the locale (what
    PowerShell and cmd decode piped output with) and honours PYTHONUTF8 / PYTHONIOENCODING.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError, OSError):
                reconfigure(errors="replace")


def _apply_flags_on_resume(rt: Any, agent: Any, a: argparse.Namespace) -> None:
    """Explicit flags win over what a resumed session saved (its model, permission mode and effort)."""
    if a.model and a.model != agent.session.model:
        from bosun.llm.anthropic_provider import server_tool_definitions
        from bosun.models import get_model

        agent.set_model(a.model, server_tools=server_tool_definitions(rt.settings, get_model(a.model)))
    if a.permission_mode and a.permission_mode != agent.mode:
        agent.set_mode(a.permission_mode)
    if a.effort and a.effort != agent.current_effort:
        agent.set_effort(a.effort)


def _project_root(a: argparse.Namespace) -> Path:
    from bosun.paths import find_project_root

    return find_project_root((a.cwd or Path.cwd()).resolve())


def _ignored_note(root: Path) -> str | None:
    from bosun import trust

    files = trust.untrusted_files(root)
    if not files:
        return None
    names = ", ".join(str(f.relative_to(root)) for f in files)
    return (
        f"ignoring this project's {names} (project files can run programs, change permissions or "
        f"redirect API requests); run `bosun trust` in {root} to let them take effect"
    )


def _ask_trust(root: Path) -> None:
    """Interactive start in a project whose own config isn't trusted yet: ask once."""
    from bosun import trust

    files = trust.untrusted_files(root)
    if not files or not sys.stdin.isatty():
        return
    state = trust.trust_state(root)
    if state == "changed":
        print(f"This project's ({root}) bosun configuration changed since you trusted it:")
    elif state == "legacy":
        print(
            f"You trusted this project ({root}) before bosun recorded what its configuration was.\n"
            "Please confirm its current configuration once:"
        )
    else:
        print(f"This project ({root}) has bosun configuration of its own:")
    for f in files:
        print(f"  {f.relative_to(root)}")
    print(
        "It can run programs (hooks, MCP servers), change permission rules or modes, choose where API\n"
        "requests go and what the knowledge base returns. Only trust projects whose files you know, not a\n"
        "repository you just cloned."
    )
    try:
        answer = input("Trust this project? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer in ("y", "yes"):
        trust.trust(root)
    else:
        print("Starting without the project's configuration (run `bosun trust` later to change this).\n")


async def _headless(a: argparse.Namespace) -> int:
    prompt = " ".join(a.prompt).strip()
    if note := _ignored_note(_project_root(a)):
        print(f"bosun: {note}.", file=sys.stderr)
    piped = _read_piped_stdin()
    if piped is None:
        print(
            f"bosun: stdin is a pipe, but nothing arrived within {STDIN_GRACE_S:.0f}s; ignoring it. "
            "Add `< /dev/null` to skip the wait (Git Bash's mintty terminal looks like a pipe too).",
            file=sys.stderr,
        )
    elif piped.strip():
        prompt = f"{prompt}\n\n<stdin>\n{piped[:200_000]}\n</stdin>" if prompt else piped[:200_000]
    if not prompt:
        print("bosun: -p needs a prompt (argument or stdin)", file=sys.stderr)
        return 2
    rt = await _runtime(a)
    try:
        kb = rt.services.knowledge
        if kb is not None and rt.settings.rag.paths and (kb.is_empty() or rt.settings.rag.auto_index):
            await kb.index()  # incremental: unchanged files are skipped by mtime/size
        session = _session(rt, a)
        agent = rt.agent_for(session, approver=None)  # no approver: anything needing approval is denied
        if a.resume or a.cont:
            _apply_flags_on_resume(rt, agent, a)
        final: TurnEnded | None = None
        async with contextlib.aclosing(agent.run(prompt)) as events:
            async for ev in events:
                if a.output_format == "stream-json":  # ASCII JSON: decodes the same in any console code page
                    print(json.dumps(event_to_json(ev), default=str), flush=True)
                elif isinstance(ev, Notice) and ev.level in ("warning", "error"):
                    print(f"bosun: {ev.text}", file=sys.stderr)
                if isinstance(ev, TurnEnded):
                    final = ev
        rt.after_turn(agent)
        await rt.drain(15)
        ok = final is not None and final.stop_reason in ("end_turn", "stop_sequence")
        if a.output_format == "text":
            print(final.text if final else "")
        elif a.output_format == "json":
            print(
                json.dumps(
                    {
                        "result": final.text if final else "",
                        "is_error": not ok,
                        "stop_reason": final.stop_reason if final else None,
                        "session_id": session.id,
                        "iterations": final.iterations if final else 0,
                        "tool_calls": final.tool_calls if final else 0,
                        "cost_usd": round(final.cost_usd, 6) if final else 0,
                        "duration_s": round(final.seconds, 2) if final else 0,
                    }
                )
            )
        return 0 if ok else 1
    finally:
        await rt.aclose()


async def _interactive(a: argparse.Namespace) -> int:
    from bosun.ui.app import BosunApp

    _ask_trust(_project_root(a))
    rt = await _runtime(a)
    try:
        kb = rt.services.knowledge
        if kb is not None and rt.settings.rag.paths and kb.is_empty():
            # First run: index before the session's system prompt advertises the knowledge base.
            from rich.console import Console

            with Console().status("Indexing the knowledge base (first run)…"):
                await kb.index()
        app = BosunApp(rt, _session(rt, a))
        if a.resume or a.cont:
            _apply_flags_on_resume(rt, app.agent, a)
            app.console.print(f"[dim]Resumed {app.session.id} ({len(app.session.messages)} messages)[/]")
            app.replay_tail()
        if kb is not None and rt.settings.rag.auto_index and rt.settings.rag.paths:
            rt._spawn(kb.index())  # incremental refresh in the background
        return await app.run(" ".join(a.prompt).strip() or None)
    finally:
        await rt.aclose()


def _eval_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bosun eval",
        description="Run domain packs' evaluation scenarios (evals/*.toml in each pack). By default each "
        "scenario's scripted model runs, which tests the harness and the pack without an API key; --live "
        "gives the prompt to a real model and checks the outcome (this costs money).",
    )
    p.add_argument("packs", nargs="*", help="Packs to evaluate (default: every pack that has scenarios).")
    p.add_argument(
        "-s",
        "--scenario",
        action="append",
        default=[],
        metavar="NAME",
        help="Only this scenario (repeatable).",
    )
    p.add_argument("--live", action="store_true", help="Use a real model instead of the scenarios' scripts.")
    p.add_argument("-m", "--model", help="Model for --live runs (default: bosun's default model).")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument(
        "--max-cost",
        type=float,
        metavar="USD",
        help="--live: stop a scenario above this cost (default: its own).",
    )
    p.add_argument("--json", type=Path, metavar="FILE", help="Also write the full report as JSON.")
    p.add_argument("--keep", action="store_true", help="Keep each scenario's workspace and print its path.")
    p.add_argument("--list", action="store_true", help="List the scenarios and exit.")
    p.add_argument("--cwd", type=Path, help="Look for packs as if started in this directory.")
    p.add_argument("--debug", action="store_true", help="Verbose logging to ~/.bosun/logs/bosun.log.")
    return p


async def _eval(a: argparse.Namespace) -> int:
    from bosun import trust
    from bosun.packs import available_packs
    from bosun.packs.evals import ScenarioResult, load_scenarios, run_all, tag_summary
    from bosun.paths import find_project_root

    if a.max_cost is not None and a.max_cost <= 0:
        print("bosun eval: --max-cost must be positive", file=sys.stderr)
        return 2
    root = find_project_root((a.cwd or Path.cwd()).resolve())
    packs, problems = available_packs(root, trusted=trust.is_trusted(root))
    unknown = [n for n in a.packs if n not in packs]
    if unknown:
        print(
            f"bosun eval: no pack {', '.join(unknown)} (available: {', '.join(sorted(packs))})",
            file=sys.stderr,
        )
        return 2
    broken = 0
    items = []
    for name in a.packs or sorted(packs):
        try:
            scenarios = load_scenarios(packs[name])
        except ValueError as e:
            print(f"✘ {name}: {e}")
            broken += 1
            continue
        for sc in scenarios:
            if not a.scenario or sc.name in a.scenario or sc.id in a.scenario:
                items.append((packs[name], sc))
    for p in problems:
        if p.name in a.packs:
            print(f"✘ {p.name} ({p.origin}): {p.error}")
            broken += 1
    if a.list:
        for _, sc in items:
            tags = f" [{', '.join(sc.spec.tags)}]" if sc.spec.tags else ""
            print(f"{sc.id:<44} {sc.spec.description}{tags}")
        return 0 if not broken else 1
    if not items:
        print("bosun eval: no scenarios to run", file=sys.stderr)
        return 1 if broken else 2
    mode = "live: a real model" if a.live else "scripted: each scenario's own model script, no API key"
    print(f"Running {len(items)} scenario{'s' if len(items) != 1 else ''} ({mode}).\n")

    def show(r: ScenarioResult) -> None:
        passed = sum(c.ok for c in r.checks)
        cost = f" · ${r.cost_usd:.4f}" if a.live else ""
        print(
            f"{'✔' if r.passed else '✘'} {r.id:<44} {passed}/{len(r.checks)} checks · {r.tool_calls} call{'' if r.tool_calls == 1 else 's'} · "
            f"{r.approvals} asked · {r.seconds:.1f}s{cost}"
        )
        if r.error:
            print(f"    ✘ {r.error}")
        if r.stop in ("budget", "timeout", "max_turns"):
            print(f"    stopped: {r.stop}")
        for c in r.checks:
            if not c.ok:
                detail = c.detail.replace("\n", "\n      ")
                print(f"    ✘ {c.check}" + (f": {detail}" if detail else ""))
        if r.workspace:
            print(f"    workspace: {r.workspace}")

    results = await run_all(
        items,
        on_result=show,
        live=a.live,
        model=a.model,
        effort=a.effort,
        max_cost_usd=a.max_cost,
        keep=a.keep,
    )
    ok = sum(r.passed for r in results)
    tags = " · ".join(f"{t} {p}/{n}" for t, (p, n) in tag_summary(results).items())
    total_cost = f" · ${sum(r.cost_usd for r in results):.4f}" if a.live else ""
    print(f"\nBy tag: {tags}\n{ok} of {len(results)} passed{total_cost}.")
    if a.json:
        report = {
            "mode": "live" if a.live else "scripted",
            "model": a.model,
            "passed": ok,
            "total": len(results),
            "results": [r.to_json() for r in results],
        }
        a.json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Report: {a.json}")
    return 0 if ok == len(results) and not broken else 1


def _web_parser() -> argparse.ArgumentParser:
    p = _parser()
    p.prog = "bosun web"
    p.description = "Serve the agent as a local web page (loopback only, opened with a private link)."
    p.add_argument("--port", type=int, default=0, help="Port to listen on (default: any free port).")
    p.add_argument("--no-open", action="store_true", help="Print the link instead of opening a browser.")
    return p


async def _web(a: argparse.Namespace) -> int:
    from bosun.web import serve

    _ask_trust(_project_root(a))
    rt = await _runtime(a)
    try:
        kb = rt.services.knowledge
        if kb is not None and rt.settings.rag.paths and kb.is_empty():
            print("Indexing the knowledge base (first run)…", flush=True)
            await kb.index()
        session = _session(rt, a)
        if kb is not None and rt.settings.rag.auto_index and rt.settings.rag.paths:
            rt._spawn(kb.index())
        resumed = bool(a.resume or a.cont)

        async def open_project(path: Path, pack: str | None = None) -> Any:
            from bosun.runtime import Runtime

            # Other folders, and this one rebuilt after a pack or trust change: your per-project pack
            # choice applies there, so --pack (meant for the folder bosun web started in) doesn't. `pack`
            # is the workbench's own override (a safe rebuild with no pack after revoking trust).
            overrides = {k: v for k, v in _overrides(a).items() if k != "pack"}
            if pack is not None:
                overrides["pack"] = pack
            return await Runtime.create(
                cwd=path, overrides=overrides, provider=_test_provider(), start_mcp=not a.no_mcp
            )

        return await serve(
            rt,
            session,
            port=a.port,
            open_browser=not a.no_open,
            on_agent=(lambda agent: _apply_flags_on_resume(rt, agent, a)) if resumed else None,
            factory=open_project,
        )
    finally:
        await rt.aclose()


async def _subcommand(argv: list[str]) -> int:
    cmd, rest = argv[0], argv[1:]
    a = _parser().parse_args([])
    if cmd == "index":
        force = "--force" in rest
        paths = [x for x in rest if x != "--force"] or None
        rt = await _runtime(a, start_mcp=False)
        try:
            kb = rt.services.knowledge
            if kb is None:
                from bosun.config import RagConfig
                from bosun.rag.embeddings import make_embedder
                from bosun.rag.knowledge import KnowledgeBase

                if not paths:
                    print(
                        "No [rag] paths configured. Pass paths (bosun index docs/) or set rag.paths in .bosun/config.toml."
                    )
                    return 2
                from bosun.paths import project_state_dir

                project_state_dir(rt.root)  # .bosun/.gitignore keeps knowledge.db out of git
                kb = rt.services.knowledge = KnowledgeBase(  # owned by rt from here: closed by aclose()
                    rt.root,
                    RagConfig(**{**rt.settings.rag.model_dump(), "paths": paths}),
                    rt.embedder or make_embedder(rt.settings.rag, rt.credentials.get),
                )
            rep = await kb.index(
                paths, force=force, progress=lambda p, i, n: print(f"\r[{i}/{n}] {p[:70]:<70}", end="")
            )
            print(
                f"\n+{rep.added} new, {rep.updated} updated, {rep.removed} removed, {rep.unchanged} unchanged, "
                f"{rep.chunks} chunks, {rep.embedded} embedded in {rep.seconds:.1f}s"
            )
            for e in rep.errors:
                print("  error:", e)
            print(json.dumps(kb.stats()))
            return 0
        finally:
            await rt.aclose()
    if cmd == "sessions":
        rt = await _runtime(a, start_mcp=False)
        try:
            for r in rt.store.list(str(rt.root), limit=30):
                print(f"{r['id']}  {r['messages']:>4} msgs  ${r['cost']:.3f}  {r['title']}")
            return 0
        finally:
            await rt.aclose()
    if cmd == "memory":
        rt = await _runtime(a, start_mcp=False)
        try:
            mem = rt.services.memory
            if mem is None:
                print("memory disabled")
                return 1
            sub = rest[0] if rest else "list"
            if sub == "list":
                for m in mem.list():
                    print(m.render())
            elif sub == "search" and len(rest) > 1:
                for m, s in await mem.search(" ".join(rest[1:]), 10):
                    print(f"{s:.2f}  {m.render()}")
            elif sub == "add" and len(rest) > 1:
                print(await mem.add(" ".join(rest[1:])))
            elif sub in ("forget", "delete") and len(rest) > 1 and rest[1].lstrip("#").isdigit():
                print("deleted" if mem.delete(int(rest[1].lstrip("#"))) else "not found")
            elif sub == "export":
                print(json.dumps([m.__dict__ for m in [*mem.list(limit=10_000)]], indent=1, default=str))
            else:
                print("usage: bosun memory [list | search Q | add TEXT | forget ID | export]")
            return 0
        finally:
            await rt.aclose()
    if cmd == "config":
        from bosun.config import load_settings
        from bosun.credentials import Credentials
        from bosun.paths import find_project_root

        root = find_project_root()
        print(load_settings(root, env=Credentials(root).get).model_dump_json(indent=2))
        return 0
    if cmd == "keys":
        return _keys(rest)
    if cmd == "trust":
        from bosun import trust
        from bosun.paths import find_project_root

        root = find_project_root()
        if rest[:1] == ["--remove"]:
            trust.trust(root, trusted=False)
            print(f"{root} is no longer trusted: its own config files are ignored.")
            return 0
        trust.trust(root)
        files = trust.project_files(root)
        listed = ", ".join(str(f.relative_to(root)) for f in files) or "none yet"
        print(f"Trusted {root}: its own config files take effect ({listed}).")
        return 0
    if cmd == "doctor":
        from rich.console import Console

        from bosun.ui.commands import doctor_report
        from bosun.ui.theme import THEME

        rt = await _runtime(a)
        try:
            await doctor_report(rt, Console(theme=THEME), rt.settings.model.name)
            return 0
        finally:
            await rt.aclose()
    return 2


_KEYS_USAGE = """usage: bosun keys                    show which API keys are found, and where
       bosun keys set PROVIDER       store a key in ~/.bosun/.env (mode 600; prompts without echo,
                                    or reads one line from stdin when piped)
       bosun keys unset PROVIDER     remove it again
       bosun keys path               print the path of the user-level .env file
PROVIDER is a provider name (anthropic, openai, gemini, deepseek, openrouter, or one from
[providers.*]) or the variable name itself (e.g. OPENAI_API_KEY)."""


def _keys(rest: list[str]) -> int:
    import getpass

    from bosun.config import load_settings
    from bosun.credentials import (
        Credentials,
        git_ignores,
        mask,
        remove_user_key,
        save_user_key,
        user_env_file,
    )
    from bosun.paths import find_project_root
    from bosun.providers import profiles

    root = find_project_root()
    creds = Credentials(root)
    table = profiles(load_settings(root, env=creds.get))
    sub = rest[0] if rest else "list"
    if sub == "list":
        for p in table.values():
            if not p.key_envs:
                print(f"  {p.name:<11} no key needed ({p.base_url})")
                continue
            found = creds.first(p.key_envs)
            if found:
                print(f"✔ {p.name:<11} {found[0]} = {mask(found[1])}   from {creds.source(found[0])}")
            else:
                print(f"✖ {p.name:<11} {' or '.join(p.key_envs)} not set")
        from bosun import trust

        project_env = f"{root / '.env'}" + (
            "" if trust.is_trusted(root) else " (ignored: project not trusted)"
        )
        print(
            f"\nLookup order: environment, {project_env}, {user_env_file()}. "
            "Values from .env files are not exported to commands the agent runs."
        )
        for path in creds.insecure_files():
            print(f"⚠ {path} is readable by other users: chmod 600 {path}")
        if (root / ".env").is_file() and git_ignores(root, ".env") is False:
            print(f"⚠ {root / '.env'} is not git-ignored: add .env to .gitignore so keys are never committed")
        return 0
    if sub == "path":
        print(user_env_file())
        return 0
    if sub in ("set", "unset") and len(rest) >= 2:
        target = rest[1]
        if target in table:
            if not table[target].key_envs:
                print(f"bosun: {target} needs no API key", file=sys.stderr)
                return 2
            name = table[target].key_envs[0]
        elif target.replace("_", "").isalnum() and target.upper() == target:
            name = target
        else:
            print(f"bosun: unknown provider {target!r}\n{_KEYS_USAGE}", file=sys.stderr)
            return 2
        if sub == "unset":
            removed = remove_user_key(name)
            print(
                f"Removed {name} from {user_env_file()}."
                if removed
                else f"{name} was not in {user_env_file()}."
            )
            return 0
        if sys.stdin is not None and sys.stdin.isatty():
            value = getpass.getpass(f"{name} (input hidden): ")
        else:
            value = sys.stdin.readline() if sys.stdin is not None else ""
        try:
            path = save_user_key(name, value)
        except ValueError as e:
            print(f"bosun: {e}", file=sys.stderr)
            return 2
        print(f"Saved {name} to {path} (readable only by you).")
        if os.environ.get(name):
            print(f"Note: {name} is also exported in this shell, and the exported value takes precedence.")
        return 0
    print(_KEYS_USAGE, file=sys.stderr)
    return 2


def _run(coro_fn: Any) -> int:
    try:
        return int(asyncio.run(coro_fn()))
    except AuthError as e:
        print(f"bosun: {e}", file=sys.stderr)
        return 1
    except ConfigError as e:
        print(f"bosun: configuration error: {e}", file=sys.stderr)
        return 2
    except SessionNotFound as e:
        print(f"bosun: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    if moved := migrate_legacy_home():  # (first: anything else would create ~/.bosun)
        print(moved, file=sys.stderr)
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "web":
        a = _web_parser().parse_args(argv[1:])
        setup_logging(a.debug)
        if a.headless or a.prompt or a.output_format != "text":
            print("bosun web: takes no prompt, -p or --output-format; type in the browser.", file=sys.stderr)
            return 2
        if not 0 <= a.port <= 65535:
            print("bosun web: --port must be 0-65535", file=sys.stderr)
            return 2
        return _run(lambda: _web(a))
    if argv and argv[0] == "eval":
        e = _eval_parser().parse_args(argv[1:])
        setup_logging(e.debug)
        return _run(lambda: _eval(e))
    if argv and argv[0] in SUBCOMMANDS:
        setup_logging("--debug" in argv)
        args = [x for x in argv if x != "--debug"]
        return _run(lambda: _subcommand(args))
    a = _parser().parse_args(argv)
    setup_logging(a.debug)
    if not a.headless and (
        sys.stdin is None or sys.stdout is None or not sys.stdin.isatty() or not sys.stdout.isatty()
    ):
        print("bosun: interactive mode needs a terminal; use -p for headless runs.", file=sys.stderr)
        return 2
    return _run(lambda: _headless(a) if a.headless else _interactive(a))


if __name__ == "__main__":
    raise SystemExit(main())
