from rein.core.messages import (
    runnable_tool_uses,
    sanitize_assistant_content,
    serialize_sdk_blocks,
    strip_citations,
    tool_result_block,
    user_message,
    validate_history,
)


def test_fallback_echo_rule_drops_declined_attempt_blocks():
    content = [
        {"type": "thinking", "thinking": "", "signature": "s1"},
        {"type": "text", "text": "Partial answer "},
        {"type": "tool_use", "id": "t1", "name": "bash", "input": {}},
        {"type": "server_tool_use", "id": "s_unpaired", "name": "web_search", "input": {}},
        {"type": "server_tool_use", "id": "s_paired", "name": "web_search", "input": {}},
        {"type": "web_search_tool_result", "tool_use_id": "s_paired", "content": []},
        {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}},
        {"type": "thinking", "thinking": "", "signature": "s2"},
        {"type": "tool_use", "id": "t2", "name": "read_file", "input": {"path": "x"}},
    ]
    out = sanitize_assistant_content(content)
    types = [b["type"] for b in out]
    assert types == ["text", "server_tool_use", "web_search_tool_result", "fallback", "thinking", "tool_use"]
    assert [b["id"] for b in runnable_tool_uses(out)] == ["t2"]
    assert [b["id"] for b in runnable_tool_uses(content)] == ["t2"]  # never run the declined attempt's calls


def test_sanitize_drops_empty_text():
    assert sanitize_assistant_content([{"type": "text", "text": ""}, {"type": "text", "text": "x"}]) == [
        {"type": "text", "text": "x"}
    ]


def test_validate_history_detects_structural_errors():
    good = [
        user_message("hi"),
        {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "t", "input": {}}]},
        user_message(tool_result_block("a", "ok"), "reminder"),
        {"role": "system", "content": "mode changed"},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]
    assert validate_history(good) == []
    unanswered = [*good[:2], {"role": "assistant", "content": [{"type": "text", "text": "x"}]}]
    assert any("never answered" in p for p in validate_history(unanswered))
    misplaced = [good[0], good[1], user_message("text first", tool_result_block("a", "ok"))]
    assert any("must come first" in p for p in validate_history(misplaced))
    assert any("orphan" in p for p in validate_history([user_message(tool_result_block("zz", "x"))]))


def test_empty_tool_result_gets_placeholder():
    assert tool_result_block("a", "")["content"] == "(no output)"


def test_serialize_sdk_blocks_excludes_none():
    from anthropic.types.beta import BetaCompactionBlock, BetaTextBlock

    blocks = serialize_sdk_blocks(
        [
            BetaTextBlock.model_validate({"type": "text", "text": "hi", "citations": None}),
            BetaCompactionBlock.model_validate({"type": "compaction", "content": "sum", "signature": "sig"}),
        ]
    )
    assert blocks == [
        {"type": "text", "text": "hi"},
        {"type": "compaction", "content": "sum", "signature": "sig"},
    ]


def test_strip_citations():
    assert strip_citations([{"type": "text", "text": "a", "citations": [{"x": 1}]}]) == [
        {"type": "text", "text": "a"}
    ]
