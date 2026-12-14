"""Event renderer for one agent turn (rich Live region + permanent output)."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, cast

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.markdown import Markdown
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from bosun.config import Settings
from bosun.core import events as E
from bosun.ui.mdstream import MarkdownStream
from bosun.ui.theme import BULLET, ELBOW, MODE_LABEL, TODO_GLYPH, code_theme


def fmt_tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def fmt_secs(s: float) -> str:
    return f"{int(s // 60)}m {int(s % 60)}s" if s >= 60 else f"{s:.0f}s"


def render_diff(diff: str, max_lines: int) -> Text:
    out = Text()
    lines = [ln for ln in diff.splitlines() if not ln.startswith(("---", "+++"))]
    for ln in lines[:max_lines]:
        style = (
            "diff.add"
            if ln.startswith("+")
            else "diff.del"
            if ln.startswith("-")
            else "diff.hunk"
            if ln.startswith("@@")
            else "dim"
        )
        out.append("      " + ln + "\n", style=style)
    if len(lines) > max_lines:
        out.append(f"      … {len(lines) - max_lines} more lines (/verbose to show all)\n", style="dim")
    out.rstrip()
    return out


class TurnRenderer:
    def __init__(self, console: Console, settings: Settings, *, verbose: bool = False) -> None:
        self.approved_diffs: set[str] = set()  # diffs just shown in an approval box: not repeated
        self.console = console
        self.settings = settings
        self.verbose = verbose
        self.md: MarkdownStream | None = None
        self.live: Live | None = None
        self.spinner = Spinner("dots", style="accent")
        self.verb = random.choice(settings.ui.spinner_verbs or ["Working"])
        self.activity = ""
        self.detail = ""
        self.t0 = time.monotonic()
        self.out_chars = 0
        self.citations: dict[str, str | None] = {}
        self.labels: dict[str, str] = {}
        self.last_header: str | None = None
        self.usage: E.Usage | None = None
        self.queued = ""
        self.interrupted = False

    # ------------------------------------------------------------------ live region

    def start(self) -> None:
        # Refreshed from the event loop rather than rich's background thread, so
        # rendering never races with event handling (deterministic output).
        self.live = Live(
            console=self.console,
            auto_refresh=False,
            transient=True,
            get_renderable=self._render,
            redirect_stdout=False,
            redirect_stderr=False,
        )
        self.live.start(refresh=True)
        try:
            self._ticker: asyncio.Task[None] | None = asyncio.get_running_loop().create_task(self._tick())
        except RuntimeError:
            self._ticker = None

    async def _tick(self) -> None:
        while self.live is not None:
            await asyncio.sleep(0.08)
            if self.live is not None:
                self.live.refresh()

    def stop(self) -> None:
        ticker = getattr(self, "_ticker", None)
        if ticker is not None:
            ticker.cancel()
            self._ticker = None
        if self.live is not None:
            self.live.stop()
            self.live = None

    pause = stop

    def resume(self) -> None:
        if self.live is None:
            self.start()

    def _render(self) -> RenderableType:
        parts: list[RenderableType] = []
        if self.md is not None and (tail := self.md.live(max(4, self.console.size.height - 8))) is not None:
            parts.append(tail)
        status = Text.assemble(
            (f"{self.activity or self.verb}… ", "accent"),
            (
                f"({fmt_secs(time.monotonic() - self.t0)} · ↓ {fmt_tokens(self.out_chars // 4)} tokens · esc to interrupt)",
                "dim",
            ),
        )
        if self.detail:
            status.append(f"\n  {ELBOW}  {self.detail[: self.console.width - 8]}", style="dim")
        if self.queued:
            status.append(f"\n  ⏎ queued: {self.queued[-60:]}", style="muted")
        self.spinner.update(text=status)
        parts.append(Text(""))
        parts.append(self.spinner)
        return Group(*parts)

    def print(self, *objs: Any, **kw: Any) -> None:
        self.console.print(*objs, **kw)

    # ------------------------------------------------------------------ helpers

    def flush_text(self) -> None:
        if self.md is not None:
            self.md.finish()
            self.md = None
            if self.citations:
                srcs = Text("  Sources: ", style="dim")
                for i, (src, title) in enumerate(self.citations.items(), 1):
                    srcs.append(
                        f"[{i}] {src}"
                        + (f" — {title}" if title and title not in src else "")
                        + ("  " if i < len(self.citations) else ""),
                        style="dim",
                    )
                self.print(srcs)
                self.citations.clear()

    def _line(self, glyph: str, body: Text | str, style: str = "") -> None:
        t = Text(f"{glyph} ", style=style)  # (no default color: white vanishes on light terminals)
        t.append(body if isinstance(body, Text) else Text(body))
        self.print(t)

    # ------------------------------------------------------------------ events

    def handle(self, ev: E.Event) -> None:
        fn = getattr(self, f"on_{type(ev).__name__}", None)
        if fn is not None:
            fn(ev)

    def on_TurnStarted(self, ev: E.TurnStarted) -> None:
        self.activity = ""

    def on_TextDelta(self, ev: E.TextDelta) -> None:
        if self.md is None:
            self.md = MarkdownStream(self.console, self.settings.ui.code_theme)
        self.md.append(ev.text)
        self.out_chars += len(ev.text)
        self.activity = ""

    def on_ThinkingStarted(self, ev: E.ThinkingStarted) -> None:
        self.activity = "Thinking"

    def on_ThinkingDelta(self, ev: E.ThinkingDelta) -> None:
        self.out_chars += len(ev.text)

    def on_ThinkingEnded(self, ev: E.ThinkingEnded) -> None:
        self.activity = ""
        text = ev.text.strip()
        if not text or not self.settings.ui.show_thinking:
            return
        self.flush_text()
        if ev.kind == "thinking" and self.settings.model.thinking_display == "updates":  # progress notes
            grid = Table.grid(padding=(0, 1))
            grid.add_column(width=1)
            grid.add_column()
            grid.add_row(
                Text(BULLET), Markdown(text, code_theme=cast(str, code_theme(self.settings.ui.code_theme)))
            )
            self.print(grid)
        else:
            lines = text.splitlines()
            shown = lines if self.verbose else lines[:4]
            body = Text("\n".join(shown) + ("\n…" if len(lines) > len(shown) else ""), style="italic dim")
            self.print(Text(f"✻ Thinking ({ev.seconds:.0f}s)", style="dim"))
            self.print(Text("  ") + body)

    def on_ToolCallStreaming(self, ev: E.ToolCallStreaming) -> None:
        self.flush_text()
        self.activity = f"Preparing {ev.name}"

    def on_ToolCallReady(self, ev: E.ToolCallReady) -> None:
        self.flush_text()
        self.labels[ev.id] = ev.label
        self.last_header = ev.id
        name, _, rest = ev.label.partition("(")
        body = Text(name, style="tool")
        if rest:
            body.append("(" + rest, style="muted")
        self._line(BULLET, body, "accent")
        self.activity = f"Running {name}"
        self.detail = ""

    def on_ToolProgress(self, ev: E.ToolProgress) -> None:
        self.detail = ev.text

    def on_ToolCallFinished(self, ev: E.ToolCallFinished) -> None:
        self.detail = ""
        self.activity = ""
        style = "err" if ev.is_error else "muted"
        prefix = "" if ev.id == self.last_header else f"{self.labels.get(ev.id, ev.name)} · "
        self.print(Text(f"  {ELBOW}  ", style="dim") + Text(prefix + ev.summary, style=style))
        if ev.display and ev.display.get("kind") == "diff" and ev.display.get("diff"):
            diff = ev.display["diff"]
            if diff in self.approved_diffs:  # (you just read it in the approval box)
                self.approved_diffs.discard(diff)
            else:
                self.print(render_diff(diff, 400 if self.verbose else 24))
        elif ev.preview and (self.verbose or ev.is_error or ev.name in ("bash", "task", "sql_query")):
            lines = ev.preview.splitlines()[: 40 if self.verbose else 5]
            self.print(Text("\n".join("     " + ln[: self.console.width - 6] for ln in lines), style="dim"))

    def on_Citation(self, ev: E.Citation) -> None:
        self.citations.setdefault(ev.source, ev.title)

    def on_ServerToolUse(self, ev: E.ServerToolUse) -> None:
        self.flush_text()
        self._line(BULLET, Text.assemble((ev.name, "tool"), (f"({ev.detail})", "muted")), "accent")

    def on_Usage(self, ev: E.Usage) -> None:
        self.usage = ev

    def on_Notice(self, ev: E.Notice) -> None:
        glyph, style = {"error": ("✖", "err"), "warning": ("⚠", "warn")}.get(ev.level, ("ℹ", "info"))
        self.flush_text()
        self.print(Text(f"  {glyph} {ev.text}", style=style))

    def on_StreamReset(self, ev: E.StreamReset) -> None:
        if self.md is not None:
            self.md.discard()
        self.print(Text(f"  ↻ retrying ({ev.reason})", style="dim"))

    def on_CompactionStarted(self, ev: E.CompactionStarted) -> None:
        self.flush_text()
        self.activity = "Compacting conversation"

    def on_CompactionFinished(self, ev: E.CompactionFinished) -> None:
        self.activity = ""
        if ev.ok:
            self.print(
                Text(
                    f"✻ Conversation compacted ({fmt_tokens(ev.tokens_before)} tokens → "
                    f"{fmt_tokens(ev.summary_chars // 4)}-token summary, {ev.mode})",
                    style="dim",
                )
            )

    def on_IncidentUpdated(self, ev: E.IncidentUpdated) -> None:
        inc = ev.incident
        if not inc:
            return
        self.flush_text()
        hyps = inc.get("hypotheses", [])
        tally = ", ".join(f"H{h['id']} {h['status']}" for h in hyps[-4:])
        self.print(
            Text(f"     ◆ {inc.get('id')} ", style="accent")
            + Text(f"[{inc.get('severity')}, {inc.get('status')}] ", style="bold")
            + Text(
                f"{len(inc.get('evidence', []))} evidence" + (f" · {tally}" if tally else ""), style="muted"
            )
        )

    def on_TodosUpdated(self, ev: E.TodosUpdated) -> None:
        self.flush_text()
        for t in ev.todos:
            st = t.get("status", "pending")
            style = {"completed": "todo.done", "in_progress": "todo.active"}.get(st, "")
            self.print(
                Text(f"     {TODO_GLYPH.get(st, '☐')} ", style="dim")
                + Text(t.get("content", ""), style=style)
            )

    def on_ModeChanged(self, ev: E.ModeChanged) -> None:
        label = MODE_LABEL.get(ev.mode) or "default permission mode"
        self.print(Text(f"  {label}", style=f"mode.{ev.mode}" if ev.mode != "default" else "dim"))

    def on_MemoryRecalled(self, ev: E.MemoryRecalled) -> None:
        noun = "memory" if ev.count == 1 else "memories"
        self.print(Text(f"  {ELBOW}  recalled {ev.count} {noun}", style="dim"))
        if self.verbose:
            for it in ev.items:
                self.print(Text(f"     {it}", style="dim"))

    def on_Refusal(self, ev: E.Refusal) -> None:
        self.flush_text()
        why = f" ({ev.category})" if ev.category else ""
        self.print(Text(f"✖ The model declined this request{why}.", style="err"))
        if ev.explanation:
            self.print(Text(f"  {ev.explanation}", style="dim"))

    def on_SubagentEvent(self, ev: E.SubagentEvent) -> None:
        inner = ev.event
        if isinstance(inner, E.ToolCallReady):
            self.print(
                Text(f"     {ELBOW} ", style="dim")
                + Text(f"{ev.description}: ", style="muted")
                + Text(inner.label, style="dim")
            )
            self.detail = f"{ev.description}: {inner.label}"
        elif isinstance(inner, E.ToolCallFinished) and inner.is_error:
            self.print(Text(f"        ✖ {inner.summary}", style="err"))
        elif isinstance(inner, E.Notice) and inner.level == "error":
            self.print(Text(f"        ✖ {inner.text}", style="err"))

    def on_TurnEnded(self, ev: E.TurnEnded) -> None:
        self.flush_text()
        if ev.seconds >= 30 or ev.tool_calls >= 8:
            self.print(
                Text(
                    f"✻ Worked for {fmt_secs(ev.seconds)} · {ev.tool_calls} tool calls · ${ev.cost_usd:.3f}",
                    style="dim",
                )
            )

    def interrupted_notice(self) -> None:
        self.flush_text()
        self.print(Text(f"  {ELBOW}  Interrupted · tell Bosun what to do instead", style="warn"))
