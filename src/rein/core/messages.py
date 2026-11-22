"""Message and content-block helpers.

The transcript uses the Messages API wire format (plain JSON dicts) as its
canonical representation, so persistence is trivial and nothing is lost in
translation. Invariants enforced here:

* **Append-only.** On models with preserved thinking, editing an earlier turn
  invalidates every later thinking block (and the prompt cache). Repairs are
  therefore always *appends* (e.g. answering a dangling ``tool_use``).
* **Fallback echo rule.** After a mid-stream server-side fallback, thinking /
  tool_use blocks emitted *before* the last ``fallback`` block belong to the
  declined attempt: they must not be executed or echoed back.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from typing import Any

Block = dict[str, Any]
Message = dict[str, Any]

INTERRUPTED_SENTINEL = "This part of the response was interrupted before it finished."


def text_block(text: str) -> Block:
    return {"type": "text", "text": text}


def user_message(*parts: str | Block) -> Message:
    return {"role": "user", "content": [text_block(p) if isinstance(p, str) else p for p in parts]}


def system_message(text: str) -> Message:
    return {"role": "system", "content": text}


def tool_result_block(tool_use_id: str, content: str | list[Block], *, is_error: bool = False) -> Block:
    if isinstance(content, str) and not content:
        content = "(no output)"  # empty tool_result text is rejected by the API
    block: Block = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}
    if is_error:
        block["is_error"] = True
    return block


def blocks(msg: Message) -> list[Block]:
    c = msg.get("content")
    if isinstance(c, str):
        return [text_block(c)] if c else []
    return list(c or [])


def serialize_sdk_blocks(sdk_blocks: Iterable[Any]) -> list[Block]:
    """SDK pydantic blocks -> JSON dicts that the API accepts back verbatim.

    ``exclude_none`` matters: a plain dump adds ``citations: null`` / ``text: null``
    which the API rejects on compaction blocks.
    """
    out: list[Block] = []
    for b in sdk_blocks:
        if isinstance(b, dict):
            out.append(b)
        else:
            out.append(b.to_dict(exclude_none=True))
    return out


_PRE_FALLBACK_DROP = {"thinking", "redacted_thinking", "tool_use"}


def sanitize_assistant_content(content: Sequence[Block]) -> list[Block]:
    """Apply the fallback echo rule and drop empty text blocks.

    Before the *last* ``fallback`` block: drop thinking, redacted_thinking and
    tool_use blocks, plus any ``server_tool_use`` whose result never arrived.
    The fallback block itself stays exactly where it was (the API uses its
    position to validate the thinking around it).
    """
    last_fb = max((i for i, b in enumerate(content) if b.get("type") == "fallback"), default=-1)
    result_ids = {b.get("tool_use_id") for b in content if str(b.get("type", "")).endswith("_tool_result")}
    out: list[Block] = []
    for i, b in enumerate(content):
        t = b.get("type")
        if i < last_fb:
            if t in _PRE_FALLBACK_DROP:
                continue
            if t == "server_tool_use" and b.get("id") not in result_ids:
                continue
        if t == "text" and not b.get("text"):
            continue  # the API rejects empty text blocks on replay
        out.append(b)
    return out


def runnable_tool_uses(content: Sequence[Block]) -> list[Block]:
    """Client tool calls the harness must execute (after the last fallback boundary)."""
    last_fb = max((i for i, b in enumerate(content) if b.get("type") == "fallback"), default=-1)
    return [b for i, b in enumerate(content) if i > last_fb and b.get("type") == "tool_use"]


def assistant_text(content: Sequence[Block]) -> str:
    return "".join(b.get("text", "") for b in content if b.get("type") == "text")


def strip_citations(content: Sequence[Block]) -> list[Block]:
    """Text blocks with citations may not appear in user content (API 2026-10-21)."""
    return [{k: v for k, v in b.items() if k != "citations"} for b in content]


def has_compaction_block(messages: Sequence[Message]) -> bool:
    return any(b.get("type") == "compaction" for m in messages[:1] for b in blocks(m))


def pending_tool_use_ids(messages: Sequence[Message]) -> list[str]:
    """IDs of tool_use blocks in the final assistant message that lack results."""
    if not messages or messages[-1].get("role") != "assistant":
        return []
    return [b["id"] for b in runnable_tool_uses(blocks(messages[-1]))]


def validate_history(messages: Sequence[Message]) -> list[str]:
    """Structural checks the API would reject (used by the tests after every scenario)."""
    problems: list[str] = []
    pending: set[str] = set()
    for i, m in enumerate(messages):
        role = m.get("role")
        bl = blocks(m)
        if role == "assistant":
            if pending:
                problems.append(f"messages[{i}]: tool_use {sorted(pending)} never answered")
            pending = {b["id"] for b in runnable_tool_uses(bl)}
        elif role == "user":
            results = [b for b in bl if b.get("type") == "tool_result"]
            ids = {b.get("tool_use_id") for b in results}
            if pending and ids != pending:
                got = sorted(str(x) for x in ids)
                problems.append(f"messages[{i}]: tool_result ids {got} != pending {sorted(pending)}")
            if results and bl[: len(results)] != results:
                problems.append(f"messages[{i}]: tool_result blocks must come first")
            if not pending and results:
                problems.append(f"messages[{i}]: orphan tool_result")
            pending = set()
        elif role == "system":
            if i == 0:
                problems.append("messages[0]: system message cannot be first")
        else:
            problems.append(f"messages[{i}]: unknown role {role!r}")
    return problems


def _text_tokens(s: str) -> int:
    """~3.5 chars/token for code and Latin-script prose; ~1 token per CJK character.

    Non-ASCII text is estimated from its UTF-8 size (C speed, no per-character loop):
    each CJK character is 3 bytes, so (bytes - chars) / 2 approximates their count.
    Over- rather than under-estimating keeps compaction early instead of late.
    """
    n = len(s)
    if s.isascii():
        return max(1, int(n / 3.5))
    wide = (len(s.encode("utf-8", "surrogatepass")) - n) / 2
    return max(1, int((n - wide) / 3.5 + wide))


def estimate_tokens(obj: Any) -> int:
    """Cheap token estimate (see :func:`_text_tokens`).

    Only used for content appended since the last API response; the API's own
    ``usage`` numbers anchor the total, so the estimate's error never compounds.
    """
    if obj is None:
        return 0
    if isinstance(obj, str):
        return _text_tokens(obj)
    if isinstance(obj, list):
        return sum(estimate_tokens(x) for x in obj)
    if isinstance(obj, dict):
        t = obj.get("type")
        if t == "image":
            return 1600
        if t == "document":
            return 3000
        if t in ("thinking", "redacted_thinking"):
            return estimate_tokens(obj.get("thinking", ""))
        if t == "reasoning":
            return estimate_tokens(obj.get("text", ""))
        if "content" in obj and "role" in obj:
            return 4 + estimate_tokens(obj["content"])
        if t == "text":
            return estimate_tokens(obj.get("text", ""))
        if t == "tool_result":
            return 8 + estimate_tokens(obj.get("content"))
        if t == "tool_use":
            return 12 + estimate_tokens(json.dumps(obj.get("input", {}), ensure_ascii=False))
        return estimate_tokens(json.dumps(obj, ensure_ascii=False))
    return estimate_tokens(str(obj))
