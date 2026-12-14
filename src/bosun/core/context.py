"""Context management.

Three mechanisms keep a long session inside its budget without ever editing
earlier turns (which on preserved-thinking models would invalidate later
thinking blocks and the prompt cache):

1. **Tool-result truncation at insertion time** (see the executor): oversized
   outputs are spilled to disk and replaced by a head/tail excerpt *before*
   they enter the transcript.
2. **Server-side context editing** (``clear_tool_uses``): the API clears old
   tool results from its view; ``clear_at_least`` makes each clear large
   enough to pay for the cache rewrite it causes.
3. **Compaction** at a turn boundary: on-demand server compaction returns a
   signed summary block that becomes the first message of the window; models
   without it get client-side "simple compaction" (a summary message replaces
   the whole window and no earlier thinking is replayed).

Token accounting is anchored on the API's ``usage`` for the latest response;
only content appended since then is estimated, so errors never accumulate.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from bosun.config import Settings
from bosun.core.messages import (
    Block,
    Message,
    assistant_text,
    estimate_tokens,
    pending_tool_use_ids,
    user_message,
)
from bosun.core.prompts import COMPACTION_INSTRUCTIONS
from bosun.core.session import Session, SessionStore
from bosun.llm.base import ContextOverflowError, ModelRequest, ModelResponse, Provider, complete
from bosun.models import ModelSpec, get_model

log = logging.getLogger(__name__)

NEVER_CLEAR = ["todo_write", "exit_plan_mode", "memory_save"]
SHRUNK_TEXT_CHARS = 4_000  # per user-side block, when the window itself no longer fits


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head, tail = int(limit * 0.75), int(limit * 0.2)
    return f"{text[:head]}\n[... {len(text) - head - tail:,} characters omitted for the summary ...]\n{text[-tail:]}"


def _shrink_block(b: Block, limit: int) -> Block:
    t = b.get("type")
    if t == "text":
        return {**b, "text": _clip(str(b.get("text", "")), limit)}
    if t in ("image", "document"):
        return {"type": "text", "text": f"[{t} omitted for the summary]"}
    if t == "tool_result":
        c = b.get("content")
        if isinstance(c, str):
            return {**b, "content": _clip(c, limit)}
        return {
            **b,
            "content": [_shrink_block(x, limit) for x in c or [] if isinstance(x, dict)] or "(omitted)",
        }
    if t == "search_result":
        return {**b, "content": [_shrink_block(x, limit // 2) for x in b.get("content") or []]}
    return b


def shrink_for_summary(messages: list[Message], limit: int = SHRUNK_TEXT_CHARS) -> list[Message]:
    """A smaller copy of the window for a summarization request that didn't fit.

    User-side content is clipped (tool results, pasted text, images), and so are long string inputs
    of the assistant's tool calls (write_file contents, large edits): together they are the bulk of a
    long window. Assistant text and thinking stay as they are; thinking signatures bind to the whole
    prefix, so on preserved-thinking models the API drops their thinking for this one request (the
    default ``drop_block`` behaviour), and the summary text doesn't depend on it.
    """
    out: list[Message] = []
    for m in messages:
        c = m.get("content")
        if m.get("role") == "user" and isinstance(c, list):
            m = {**m, "content": [_shrink_block(b, limit) if isinstance(b, dict) else b for b in c]}
        elif m.get("role") == "user" and isinstance(c, str):
            m = {**m, "content": _clip(c, limit)}
        elif m.get("role") == "assistant" and isinstance(c, list):
            m = {**m, "content": [_shrink_call(b, limit) if isinstance(b, dict) else b for b in c]}
        out.append(m)
    return out


def _shrink_call(b: Block, limit: int) -> Block:
    inp = b.get("input")
    if b.get("type") != "tool_use" or not isinstance(inp, dict):
        return b
    if not any(isinstance(v, str) and len(v) > limit for v in inp.values()):
        return b
    return {**b, "input": {k: _clip(v, limit) if isinstance(v, str) else v for k, v in inp.items()}}


@dataclasses.dataclass(slots=True)
class CompactionResult:
    ok: bool
    mode: str
    summary: str = ""
    response: ModelResponse | None = None
    error: str | None = None


class ContextManager:
    def __init__(self, settings: Settings, session: Session, store: SessionStore, provider: Provider) -> None:
        self.settings = settings
        self.session = session
        self.store = store
        self.provider = provider
        self.overhead_tokens = 0  # system + tool definitions (set by the agent)

    @property
    def spec(self) -> ModelSpec:
        return get_model(self.session.model)

    def budget(self) -> int:
        spec = self.spec
        hard_limit = spec.context_window - min(self.settings.model.max_tokens, spec.max_output)
        return max(20_000, min(self.settings.context.budget_tokens, hard_limit))

    def estimated_tokens(self) -> int:
        s, st = self.session, self.session.state
        measured, at = st.get("ctx_tokens"), st.get("ctx_at")
        if measured is None or at is None or at < s.active_from or at > len(s.messages):
            return self.overhead_tokens + estimate_tokens(s.window())
        return int(measured) + estimate_tokens(s.messages[at:])

    def record(self, response: ModelResponse) -> None:
        """Call after appending the assistant message produced by ``response``."""
        st = self.session.state
        st["ctx_tokens"] = response.context.prompt_tokens + response.context.output_tokens
        st["ctx_at"] = len(self.session.messages)

    def mode(self) -> str:
        cfg = self.settings.context.compaction
        if cfg == "off":
            return "off"
        features = getattr(self.provider, "features", None)
        server_ok = self.spec.compaction and (features is None or features.compaction)
        if cfg == "client" or not server_ok:
            return "client"
        return "server"

    def should_compact(self) -> bool:
        if self.mode() == "off" or len(self.session.window()) < 2:
            return False
        if pending_tool_use_ids(self.session.window()):
            return False  # never compact mid tool round
        return self.estimated_tokens() >= self.settings.context.compact_at * self.budget()

    def editing_config(self) -> dict[str, Any] | None:
        c = self.settings.context
        if not c.clear_tool_results:
            return None
        trigger = min(c.clear_trigger_tokens, int(self.budget() * 0.6))
        return {
            "edits": [
                {
                    "type": "clear_tool_uses_20250919",
                    "trigger": {"type": "input_tokens", "value": trigger},
                    "keep": {"type": "tool_uses", "value": c.keep_tool_uses},
                    "clear_at_least": {
                        "type": "input_tokens",
                        "value": min(c.clear_at_least_tokens, trigger // 3),
                    },
                    "exclude_tools": NEVER_CLEAR,
                }
            ]
        }

    async def compact(self, base: ModelRequest, instructions: str | None = None) -> CompactionResult:
        """Summarize the current window and make the summary the new window start."""
        mode = self.mode()
        if mode == "off":
            return CompactionResult(False, mode, error="compaction disabled")
        if pending_tool_use_ids(self.session.window()):
            return CompactionResult(False, mode, error="a tool round is still open")
        instr = self.settings.context.compaction_instructions or COMPACTION_INSTRUCTIONS
        if instructions:
            instr = f"{instr}\nAdditional focus requested by the user: {instructions}"
        if mode == "server":
            res = await self._server(base, instr[:16_000])
            if res.ok:
                return res
            log.warning("server compaction failed (%s); falling back to client compaction", res.error)
        return await self._client(base, instr)

    async def _server(self, base: ModelRequest, instr: str) -> CompactionResult:
        # Same model, system and tools as the conversation: the summarizer reads them,
        # and the request reuses the conversation's cached prefix.
        req = dataclasses.replace(
            base,
            compaction={"type": "summarize", "instructions": instr},
            context_editing=None,
            max_tokens=16_000,
            allow_fallbacks=False,
            purpose="compaction",
        )
        try:
            resp = await complete(self.provider, req)
        except Exception as e:  # provider errors are reported, not fatal: we can retry later
            return CompactionResult(False, "server", error=str(e))
        block: Block | None = next(
            (b for b in reversed(resp.content) if b.get("type") == "compaction" and b.get("content")), None
        )
        if resp.stop_reason != "compaction" or block is None:
            return CompactionResult(
                False, "server", response=resp, error=f"no summary (stop_reason={resp.stop_reason})"
            )
        self.store.append(self.session, {"role": "assistant", "content": [block]}, kind="compaction")
        self._start_window_at_last()
        return CompactionResult(True, "server", summary=str(block.get("content") or ""), response=resp)

    async def _client(self, base: ModelRequest, instr: str) -> CompactionResult:
        resp: ModelResponse | None = None
        for shrink in (False, True):
            # A window that no longer fits can't be summarized as it is: retry with clipped tool output.
            window = shrink_for_summary(base.messages) if shrink else list(base.messages)
            if window and window[-1].get("role") == "system":
                # A system message must be last or followed by an assistant turn (the agent keeps this
                # invariant for the transcript; this request copy must keep it too).
                window.append({"role": "assistant", "content": [{"type": "text", "text": "(no response)"}]})
            req = dataclasses.replace(
                base,
                messages=[*window, user_message(instr)],
                context_editing=None,
                max_tokens=16_000,
                allow_fallbacks=False,
                purpose="compaction",
            )
            try:
                resp = await complete(self.provider, req)
                break
            except ContextOverflowError as e:
                if shrink:
                    return CompactionResult(False, "client", error=str(e))
                log.warning("the window is too large to summarize as is; retrying with clipped tool output")
            except Exception as e:
                return CompactionResult(False, "client", error=str(e))
        assert resp is not None
        summary = assistant_text(resp.content).strip()
        if not summary or resp.stop_reason not in ("end_turn", "stop_sequence"):
            return CompactionResult(
                False, "client", response=resp, error=f"no summary (stop_reason={resp.stop_reason})"
            )
        msg = user_message(
            "<conversation-summary>\n" + summary + "\n</conversation-summary>\n"
            "The earlier conversation was compacted into the summary above to save context."
        )
        self.store.append(self.session, msg, kind="summary")
        self._start_window_at_last()
        return CompactionResult(True, "client", summary=summary, response=resp)

    def _start_window_at_last(self) -> None:
        st = self.session.state
        st["active_from"] = len(self.session.messages) - 1
        st.pop("ctx_tokens", None)
        st.pop("ctx_at", None)
        st["compactions"] = int(st.get("compactions", 0)) + 1
        self.store.save_state(self.session)

    def breakdown(self) -> dict[str, int]:
        """Approximate composition of the current window (for /context)."""
        win = self.session.window()
        parts = {"system+tools": self.overhead_tokens, "user": 0, "assistant": 0, "tool results": 0}
        for m in win:
            content = m.get("content")
            for b in content if isinstance(content, list) else [{"type": "text", "text": content or ""}]:
                n = estimate_tokens(b)
                if b.get("type") == "tool_result":
                    parts["tool results"] += n
                elif m.get("role") == "assistant":
                    parts["assistant"] += n
                else:
                    parts["user"] += n
        return parts
