from __future__ import annotations

import json

from app.modules.proxy.claude_proxy import (
    CLAUDE_MODEL,
    REASONING_PREFIX,
    ClaudeProxyTarget,
    ResponsesBuilder,
    build_messages_request,
    decode_reasoning,
    encode_reasoning,
    messages_endpoint,
    request_headers,
    strip_claude_reasoning,
)


def _anthropic_stream() -> list[dict[str, object]]:
    return [
        {"type": "message_start", "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 90}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello"}},
        {"type": "content_block_stop", "index": 1},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "shell", "input": {}},
        },
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"cmd":'}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '"ls"}'}},
        {"type": "content_block_stop", "index": 2},
        {
            "type": "content_block_start",
            "index": 3,
            "content_block": {"type": "tool_use", "id": "toolu_2", "name": "apply_patch", "input": {}},
        },
        {
            "type": "content_block_delta",
            "index": 3,
            "delta": {"type": "input_json_delta", "partial_json": '{"input":"*** Begin Patch"}'},
        },
        {"type": "content_block_stop", "index": 3},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 7}},
        {"type": "message_stop"},
    ]


def test_request_always_targets_opus_medium_and_translates_history():
    thinking = {"type": "thinking", "thinking": "earlier", "signature": "s1"}
    body, custom = build_messages_request(
        {
            "model": "gpt-5.5",
            "reasoning": {"effort": "xhigh"},
            "instructions": "be helpful",
            "tool_choice": "required",
            "parallel_tool_calls": False,
            "tools": [
                {"type": "function", "name": "shell", "description": "run", "parameters": {"type": "object"}},
                {
                    "type": "custom",
                    "name": "apply_patch",
                    "description": "patch",
                    "format": {"type": "grammar", "syntax": "lark", "definition": "start: x"},
                },
                {"type": "web_search"},
            ],
            "input": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "env"}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                {"type": "reasoning", "summary": [], "encrypted_content": encode_reasoning(thinking)},
                {"type": "reasoning", "summary": [], "encrypted_content": "gAAAA-openai"},
                {"type": "function_call", "call_id": "call_1", "name": "shell", "arguments": '{"cmd":"ls"}'},
                {"type": "custom_tool_call", "call_id": "call_2", "name": "apply_patch", "input": "*** Begin"},
                {"type": "function_call_output", "call_id": "call_1", "output": "a.txt"},
                {"type": "message", "role": "user", "content": "next"},
            ],
        }
    )

    assert body["model"] == CLAUDE_MODEL
    assert body["output_config"] == {"effort": "medium"}
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    # The proxy sets its own cache breakpoints; a second top-level TTL conflicts with them.
    assert "cache_control" not in body
    assert body["system"] == [{"type": "text", "text": "be helpful\n\nenv"}]
    assert body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert [tool["name"] for tool in body["tools"]] == ["shell", "apply_patch"]
    assert "start: x" in body["tools"][1]["description"]
    assert custom == {"apply_patch"}
    messages = body["messages"]
    assert messages[0] == {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    assert messages[1]["role"] == "assistant"
    assert messages[1]["content"] == [
        thinking,
        {"type": "tool_use", "id": "call_1", "name": "shell", "input": {"cmd": "ls"}},
        {"type": "tool_use", "id": "call_2", "name": "apply_patch", "input": {"input": "*** Begin"}},
    ]
    # Results lead the user turn; the unanswered custom call is closed as interrupted.
    assert messages[2]["role"] == "user"
    assert messages[2]["content"][0] == {"type": "tool_result", "tool_use_id": "call_1", "content": "a.txt"}
    assert messages[2]["content"][1]["tool_use_id"] == "call_2"
    assert messages[2]["content"][1]["is_error"] is True
    assert messages[2]["content"][2] == {"type": "text", "text": "next"}


def test_stream_translation_round_trips_reasoning_and_tools():
    builder = ResponsesBuilder(model="gpt-5.5", custom_tool_names={"apply_patch"})
    events = builder.start()
    for payload in _anthropic_stream():
        events.extend(builder.on_event(payload))
    terminal = builder.finish()

    types = [event["type"] for event in events]
    assert types[:2] == ["response.created", "response.in_progress"]
    assert "response.reasoning_summary_text.delta" in types
    assert "response.output_text.delta" in types
    assert "response.function_call_arguments.delta" in types
    assert terminal["type"] == "response.completed"
    response = terminal["response"]
    assert response["usage"] == {
        "input_tokens": 100,
        "input_tokens_details": {"cached_tokens": 90},
        "output_tokens": 7,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 107,
    }
    reasoning, message, call, custom = response["output"]
    assert reasoning["summary"] == [{"type": "summary_text", "text": "plan"}]
    assert decode_reasoning(reasoning["encrypted_content"]) == {
        "type": "thinking",
        "thinking": "plan",
        "signature": "sig",
    }
    assert message["content"][0]["text"] == "Hello"
    assert call == {
        "id": call["id"],
        "type": "function_call",
        "status": "completed",
        "call_id": "toolu_1",
        "name": "shell",
        "arguments": '{"cmd":"ls"}',
    }
    assert custom["type"] == "custom_tool_call"
    assert custom["input"] == "*** Begin Patch"

    # The output replayed as the next request restores the Anthropic blocks.
    body, _ = build_messages_request({"instructions": "", "input": [*response["output"]], "tools": []})
    assert body["messages"][1]["content"][0] == {"type": "thinking", "thinking": "plan", "signature": "sig"}


def test_max_tokens_stop_is_incomplete():
    builder = ResponsesBuilder(model="m")
    builder.on_event({"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 1}})
    terminal = builder.finish()
    assert terminal["type"] == "response.incomplete"
    assert terminal["response"]["incomplete_details"] == {"reason": "max_output_tokens"}


def test_strip_claude_reasoning_only_removes_marked_items():
    foreign = {"type": "reasoning", "encrypted_content": "gAAAA"}
    marked = {"type": "reasoning", "encrypted_content": REASONING_PREFIX + "e30="}
    assert strip_claude_reasoning([foreign, marked]) == [foreign]
    assert strip_claude_reasoning("text") == "text"


def test_endpoint_and_headers():
    assert messages_endpoint("https://p.example/") == "https://p.example/v1/messages"
    assert messages_endpoint("https://p.example/v1") == "https://p.example/v1/messages"
    assert messages_endpoint("https://p.example/v1/messages") == "https://p.example/v1/messages"
    assert "authorization" in request_headers(ClaudeProxyTarget("https://p.example", "k"))
    first_party = request_headers(ClaudeProxyTarget("https://api.anthropic.com", "k"))
    assert first_party["x-api-key"] == "k" and "authorization" not in first_party
    assert json.loads(json.dumps(first_party))["anthropic-version"] == "2023-06-01"
