"""Turn model API requests relayed by the motherboard into chat transcripts.

The proxy records what clients (VS Code, CLIs, SDKs) send through it so every
conversation can be inspected on the dashboard. Parsing is best effort: an
unrecognised shape yields fewer messages, never an error.

Messages use the dashboard's history format: ``user`` and ``assistant`` text,
plus ``tool`` entries whose content is JSON ``{name, arguments, result,
status, tool_call_id}``.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

MAX_MESSAGE_CHARS = 32 * 1024
MAX_TITLE_CHARS = 60
# Endpoints whose POST bodies are conversations worth recording.
_GEMINI = re.compile(
    r"^/v1beta/models/([^/:]+):(generateContent|streamGenerateContent)$"
)
_USER_REQUEST = re.compile(r"<userRequest>\s*(.*?)\s*</userRequest>", re.S)
_TAG_BLOCK = re.compile(r"<([A-Za-z_][\w-]*)[^>]*>.*?</\1>", re.S)

Message = tuple[str, str]


def recordable(endpoint: str) -> bool:
    return endpoint in (
        "/v1/chat/completions",
        "/v1/messages",
        "/v1/responses",
    ) or bool(_GEMINI.match(endpoint))


def _cap(text: str) -> str:
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return text[: MAX_MESSAGE_CHARS - 1] + "…"


def _text(content: Any) -> str:
    """Text of a string or a list of content parts (any provider's shape)."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return ""
    pieces = []
    for part in content:
        if isinstance(part, str):
            pieces.append(part)
        elif isinstance(part, dict):
            kind = part.get("type", "text")
            if isinstance(part.get("text"), str) and kind in (
                "text",
                "input_text",
                "output_text",
            ):
                pieces.append(part["text"])
            elif kind in ("image_url", "image", "input_image") or "inlineData" in part:
                pieces.append("[image]")
    return "\n".join(piece for piece in pieces if piece)


def _arguments(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


class _Builder:
    """Collects messages, pairing tool calls with their results."""

    def __init__(self) -> None:
        self.messages: list[list[Any]] = []
        self.__calls: dict[str, dict[str, Any]] = {}

    def text(self, role: str, text: str) -> None:
        if text.strip():
            self.messages.append([role, _cap(text)])

    def call(self, call_id: str, name: str, arguments: Any) -> None:
        detail = {
            "name": name or "tool",
            "arguments": _arguments(arguments),
            "result": "",
            "status": "running",
            "tool_call_id": call_id,
        }
        self.messages.append(["tool", detail])
        if call_id:
            self.__calls[call_id] = detail

    def result(self, call_id: str, name: str, result: Any) -> None:
        text = result if isinstance(result, str) else _text(result)
        if not text and result not in (None, ""):
            text = json.dumps(result)
        detail = self.__calls.get(call_id)
        if detail is None:
            detail = {"name": name or "tool", "arguments": {}, "tool_call_id": call_id}
            self.messages.append(["tool", detail])
        detail["result"] = _cap(text)
        detail["status"] = "complete"

    def done(self) -> list[Message]:
        output = []
        for role, content in self.messages:
            if role == "tool":
                if content["status"] == "running":
                    content = {**content, "status": "complete", "result": ""}
                content = json.dumps(content)
            output.append((role, content))
        return output


def _openai_request(payload: dict[str, Any], builder: _Builder) -> None:
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "user":
            builder.text("user", _text(message.get("content")))
        elif role == "assistant":
            builder.text("assistant", _text(message.get("content")))
            for call in message.get("tool_calls") or []:
                function = (call or {}).get("function") or {}
                builder.call(
                    str(call.get("id") or ""),
                    str(function.get("name") or ""),
                    function.get("arguments"),
                )
        elif role == "tool":
            builder.result(
                str(message.get("tool_call_id") or ""),
                str(message.get("name") or ""),
                message.get("content"),
            )


def _anthropic_request(payload: dict[str, Any], builder: _Builder) -> None:
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = "assistant" if message.get("role") == "assistant" else "user"
        content = message.get("content")
        if isinstance(content, str):
            builder.text(role, content)
            continue
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                builder.text(role, str(block.get("text") or ""))
            elif block.get("type") == "tool_use":
                builder.call(
                    str(block.get("id") or ""),
                    str(block.get("name") or ""),
                    block.get("input"),
                )
            elif block.get("type") == "tool_result":
                builder.result(
                    str(block.get("tool_use_id") or ""), "", block.get("content")
                )


def _responses_request(payload: dict[str, Any], builder: _Builder) -> None:
    items = payload.get("input")
    if isinstance(items, str):
        builder.text("user", items)
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type", "message")
        if kind == "message" and item.get("role") in ("user", "assistant"):
            builder.text(item["role"], _text(item.get("content")))
        elif kind == "function_call":
            builder.call(
                str(item.get("call_id") or ""),
                str(item.get("name") or ""),
                item.get("arguments"),
            )
        elif kind == "function_call_output":
            builder.result(str(item.get("call_id") or ""), "", item.get("output"))


def _gemini_request(payload: dict[str, Any], builder: _Builder) -> None:
    for content in payload.get("contents") or []:
        if not isinstance(content, dict):
            continue
        role = "assistant" if content.get("role") == "model" else "user"
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                builder.text(role, part["text"])
            elif isinstance(part.get("functionCall"), dict):
                call = part["functionCall"]
                name = str(call.get("name") or "")
                builder.call(name, name, call.get("args"))
            elif isinstance(part.get("functionResponse"), dict):
                response = part["functionResponse"]
                name = str(response.get("name") or "")
                builder.result(name, name, response.get("response"))


def parse_request(endpoint: str, payload: dict[str, Any]) -> list[Message]:
    """Conversation messages a client sent (system prompts are omitted)."""
    builder = _Builder()
    if endpoint == "/v1/chat/completions":
        _openai_request(payload, builder)
    elif endpoint == "/v1/messages":
        _anthropic_request(payload, builder)
    elif endpoint == "/v1/responses":
        _responses_request(payload, builder)
    elif _GEMINI.match(endpoint):
        _gemini_request(payload, builder)
    return builder.done()


def _events(body: bytes) -> list[Any]:
    """Decoded JSON objects from a server-sent event stream."""
    payloads = [
        data
        for line in body.decode("utf-8", "replace").splitlines()
        if line.startswith("data:") and (data := line[5:].strip()) and data != "[DONE]"
    ]
    try:
        # One parse for the whole stream is far cheaper than one per event.
        return json.loads("[" + ",".join(payloads) + "]")
    except ValueError:
        pass
    events = []
    for data in payloads:
        try:
            events.append(json.loads(data))
        except ValueError:
            continue
    return events


def _openai_response(body: bytes, stream: bool, builder: _Builder) -> None:
    if not stream:
        choice = ((json.loads(body).get("choices") or [{}])[0]) or {}
        message = choice.get("message") or {}
        builder.text("assistant", _text(message.get("content")))
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            builder.call(
                str(call.get("id") or ""),
                str(function.get("name") or ""),
                function.get("arguments"),
            )
        return
    text: list[str] = []
    calls: dict[int, dict[str, str]] = {}
    for event in _events(body):
        for choice in event.get("choices") or [] if isinstance(event, dict) else []:
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                text.append(delta["content"])
            for call in delta.get("tool_calls") or []:
                entry = calls.setdefault(
                    int(call.get("index") or 0), {"id": "", "name": "", "arguments": ""}
                )
                function = call.get("function") or {}
                entry["id"] = call.get("id") or entry["id"]
                entry["name"] += function.get("name") or ""
                entry["arguments"] += function.get("arguments") or ""
    builder.text("assistant", "".join(text))
    for _, call in sorted(calls.items()):
        builder.call(call["id"], call["name"], call["arguments"])


def _anthropic_blocks(blocks: Any, builder: _Builder) -> None:
    for block in blocks if isinstance(blocks, list) else []:
        if block.get("type") == "text":
            builder.text("assistant", str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            builder.call(
                str(block.get("id") or ""),
                str(block.get("name") or ""),
                block.get("input"),
            )


def _anthropic_response(body: bytes, stream: bool, builder: _Builder) -> None:
    if not stream:
        _anthropic_blocks(json.loads(body).get("content"), builder)
        return
    blocks: dict[int, dict[str, Any]] = {}
    for event in _events(body):
        if not isinstance(event, dict):
            continue
        index = int(event.get("index") or 0)
        if event.get("type") == "content_block_start":
            block = dict(event.get("content_block") or {})
            block["partial"] = ""
            blocks[index] = block
        elif event.get("type") == "content_block_delta" and index in blocks:
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                blocks[index]["text"] = blocks[index].get("text", "") + str(
                    delta.get("text") or ""
                )
            elif delta.get("type") == "input_json_delta":
                blocks[index]["partial"] += str(delta.get("partial_json") or "")
    ordered = []
    for _, block in sorted(blocks.items()):
        if block.get("type") == "tool_use" and block["partial"]:
            block["input"] = _arguments(block["partial"])
        ordered.append(block)
    _anthropic_blocks(ordered, builder)


def _responses_output(response: dict[str, Any], builder: _Builder) -> None:
    for item in response.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message":
            builder.text("assistant", _text(item.get("content")))
        elif item.get("type") == "function_call":
            builder.call(
                str(item.get("call_id") or ""),
                str(item.get("name") or ""),
                item.get("arguments"),
            )


def _responses_response(body: bytes, stream: bool, builder: _Builder) -> None:
    if not stream:
        _responses_output(json.loads(body), builder)
        return
    text: list[str] = []
    for event in _events(body):
        if not isinstance(event, dict):
            continue
        if event.get("type") == "response.completed":
            _responses_output(event.get("response") or {}, builder)
            return
        if event.get("type") == "response.output_text.delta":
            text.append(str(event.get("delta") or ""))
    builder.text("assistant", "".join(text))


def _gemini_response(body: bytes, stream: bool, builder: _Builder) -> None:
    if stream:
        chunks = _events(body)
    else:
        parsed = json.loads(body)
        chunks = parsed if isinstance(parsed, list) else [parsed]
    text: list[str] = []
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        candidate = ((chunk.get("candidates") or [{}])[0]) or {}
        for part in (candidate.get("content") or {}).get("parts") or []:
            if isinstance(part.get("text"), str) and not part.get("thought"):
                text.append(part["text"])
            elif isinstance(part.get("functionCall"), dict):
                builder.text("assistant", "".join(text))
                text = []
                call = part["functionCall"]
                name = str(call.get("name") or "")
                builder.call(name, name, call.get("args"))
    builder.text("assistant", "".join(text))


def parse_response(
    endpoint: str, status: int, body: bytes, stream: bool
) -> list[Message]:
    """Assistant output (text and tool calls) from a gateway response."""
    builder = _Builder()
    if status >= 400:
        try:
            error = json.loads(body).get("error")
            message = error.get("message") if isinstance(error, dict) else error
        except (ValueError, AttributeError):
            message = body.decode("utf-8", "replace")
        detail = {
            "status": "error",
            "message": f"HTTP {status}: {str(message or '')[:500]}",
        }
        return [("status", json.dumps(detail))]
    try:
        if endpoint == "/v1/chat/completions":
            _openai_response(body, stream, builder)
        elif endpoint == "/v1/messages":
            _anthropic_response(body, stream, builder)
        elif endpoint == "/v1/responses":
            _responses_response(body, stream, builder)
        elif _GEMINI.match(endpoint):
            _gemini_response(body, stream, builder)
    except (ValueError, AttributeError, TypeError):
        pass
    return builder.done()


def model_of(endpoint: str, payload: dict[str, Any]) -> str:
    match = _GEMINI.match(endpoint)
    if match:
        return match.group(1)
    model = payload.get("model")
    return model if isinstance(model, str) else ""


def thread_of(messages: list[Message]) -> list[str]:
    """Short hashes of user messages, used to recognise a continued conversation."""
    return [
        hashlib.sha256(content.encode()).hexdigest()[:16]
        for role, content in messages
        if role == "user"
    ]


def title_of(messages: list[Message]) -> str:
    """A short title: the first <userRequest> tag (as VS Code sends), else the
    first user message with tagged context blocks removed."""
    users = [content for role, content in messages if role == "user"]
    candidates = [m.group(1) for c in users if (m := _USER_REQUEST.search(c))]
    candidates += [_TAG_BLOCK.sub(" ", content) for content in users]
    for text in candidates:
        text = " ".join(text.split())
        if not text:
            continue
        if len(text) > MAX_TITLE_CHARS:
            return text[: MAX_TITLE_CHARS - 1].rstrip() + "…"
        return text
    return "Untitled request"


def client_of(headers: Any) -> str:
    """Where a relayed request came from: X-Motherboard-Client, else User-Agent."""
    named = (headers.get("X-Motherboard-Client") or "").strip()
    if named:
        return named[:64]
    agent = (headers.get("User-Agent") or "").strip()
    if not agent:
        return "API client"
    product = agent.split()[0].split("/")[0]
    known = {
        "node": "Node.js client",
        "undici": "Node.js client",
        "python-requests": "Python (requests)",
        "python-httpx": "Python (httpx)",
        "curl": "curl",
        "OpenAI": "OpenAI SDK",
        "Anthropic": "Anthropic SDK",
    }
    return known.get(product, product[:64] or "API client")
