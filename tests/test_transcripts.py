import json

from llm_motherboard import transcripts
from llm_motherboard.history import ChatHistory


def _tool(content: str) -> dict:
    return json.loads(content)


def test_openai_request_pairs_tool_calls_with_results() -> None:
    messages = transcripts.parse_request(
        "/v1/chat/completions",
        {
            "messages": [
                {"role": "system", "content": "secret system prompt"},
                {"role": "user", "content": [{"type": "text", "text": "List files"}]},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "function": {"name": "ls", "arguments": '{"path": "."}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "a.txt"},
            ]
        },
    )
    assert [role for role, _ in messages] == ["user", "tool"]
    assert messages[0][1] == "List files"
    tool = _tool(messages[1][1])
    assert tool["name"] == "ls"
    assert tool["arguments"] == {"path": "."}
    assert tool["result"] == "a.txt"
    assert tool["status"] == "complete"


def test_streamed_responses_are_reassembled_for_each_api() -> None:
    openai = (
        b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"t",'
        b'"function":{"name":"run","arguments":"{\\"a\\":"}}]}}]}\n\n'
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        b'"function":{"arguments":"1}"}}]}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    parsed = transcripts.parse_response("/v1/chat/completions", 200, openai, True)
    assert parsed[0] == ("assistant", "Hello")
    assert _tool(parsed[1][1])["arguments"] == {"a": 1}

    anthropic = (
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"text","text":""}}\n\n'
        b'data: {"type":"content_block_delta","index":0,'
        b'"delta":{"type":"text_delta","text":"Hi there"}}\n\n'
    )
    assert transcripts.parse_response("/v1/messages", 200, anthropic, True) == [
        ("assistant", "Hi there")
    ]

    gemini = (
        b'data: {"candidates":[{"content":{"parts":[{"text":"po"}]}}]}\n\n'
        b'data: {"candidates":[{"content":{"parts":[{"text":"ng"}]}}]}\n\n'
    )
    path = "/v1beta/models/g:streamGenerateContent"
    assert transcripts.parse_response(path, 200, gemini, True) == [
        ("assistant", "pong")
    ]
    assert transcripts.model_of(path, {}) == "g"

    error = transcripts.parse_response(
        "/v1/messages", 429, b'{"error":{"message":"slow down"}}', False
    )
    assert error[0][0] == "status"
    assert "slow down" in _tool(error[0][1])["message"]


def test_title_prefers_user_request_tag_and_client_names() -> None:
    wrapped = (
        "<context>lots of noise</context>\n<userRequest>\nFix the bug\n</userRequest>"
    )
    assert transcripts.title_of([("user", wrapped)]) == "Fix the bug"
    assert transcripts.title_of([("user", "<a>x</a> plain")]) == "plain"
    # VS Code sends instructions as the first user message; the request comes later.
    assert (
        transcripts.title_of(
            [("user", "Follow these rules."), ("user", "<userRequest>Hi</userRequest>")]
        )
        == "Hi"
    )
    assert transcripts.client_of({"X-Motherboard-Client": "VS Code"}) == "VS Code"
    assert transcripts.client_of({"User-Agent": "curl/8.5"}) == "curl"
    assert transcripts.client_of({}) == "API client"


def test_recorded_requests_continue_the_same_conversation() -> None:
    history = ChatHistory()
    first = [("user", "one"), ("assistant", "1")]
    a = history.record_external(
        "VS Code", transcripts.thread_of(first), "one", "m", first
    )
    second = first + [("user", "two"), ("assistant", "2")]
    b = history.record_external(
        "VS Code", transcripts.thread_of(second), "one", "m", second
    )
    assert a == b
    assert [m["content"] for m in history.get(a)["messages"]] == [
        "one",
        "1",
        "two",
        "2",
    ]
    # A different client or an unrelated first message starts a new conversation.
    other = history.record_external(
        "curl", transcripts.thread_of(first), "one", "m", first
    )
    fresh = [("user", "unrelated")]
    new = history.record_external(
        "VS Code", transcripts.thread_of(fresh), "x", "m", fresh
    )
    assert len({a, other, new}) == 3
    listed = {item["id"]: item for item in history.list()}
    assert listed[a]["source"] == "integration"
    assert listed[a]["client"] == "VS Code"


def test_recorded_conversations_are_capped() -> None:
    history = ChatHistory()
    kept = history.create("Mine", "agent")
    for index in range(5):
        messages = [("user", f"q{index}")]
        history.record_external(
            "c", transcripts.thread_of(messages), "t", "m", messages, limit=3
        )
    sources = [item["source"] for item in history.list()]
    assert sources.count("integration") == 3
    assert history.get(kept["id"])["source"] == "motherboard"
