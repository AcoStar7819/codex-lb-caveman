"""Per-key Claude proxy routing: Responses API <-> Anthropic Messages translation.

Keys with ``claude_proxy_enabled`` send their HTTP Responses turns to the
operator-configured Claude Code proxy. The upstream request always targets
Claude Opus 5.5 at ``medium`` effort, whatever model or effort the client asked
for, and the Anthropic event stream is rebuilt into Responses events.

Anthropic thinking blocks must be replayed unchanged on the next turn, so each
one is handed to the client as a ``reasoning`` item whose ``encrypted_content``
carries the block; Codex sends it back and the block is restored.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import re
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from app.core.clients.http import lease_model_source_session
from app.core.clock import REAL_CLOCK, Clock
from app.core.config.settings_cache import get_settings_cache
from app.core.crypto import TokenEncryptor
from app.core.types import JsonValue

CLAUDE_MODEL = "claude-opus-5-5"
CLAUDE_EFFORT = "medium"
ANTHROPIC_VERSION = "2023-06-01"
REASONING_PREFIX = "claude-proxy:v1:"
DEFAULT_MAX_TOKENS = 64000
MAX_TOKENS_CEILING = 128000
# Claude Opus 5.5 list prices, USD per token.
_INPUT_PRICE = 4.00 / 1_000_000
_CACHE_WRITE_PRICE = 5.00 / 1_000_000
_CACHE_READ_PRICE = 0.20 / 1_000_000
_OUTPUT_PRICE = 20.00 / 1_000_000
_TOOL_ID_INVALID = re.compile(r"[^a-zA-Z0-9_-]")
_CUSTOM_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"input": {"type": "string", "description": "Raw tool input."}},
    "required": ["input"],
}
_UPSTREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=30, sock_read=600)


class ClaudeProxyError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class ClaudeProxyTarget:
    url: str
    api_key: str


async def load_claude_proxy_target() -> ClaudeProxyTarget | None:
    settings = await get_settings_cache().get()
    url = settings.claude_proxy_url
    encrypted = settings.claude_proxy_api_key_encrypted
    if not url or encrypted is None:
        return None
    return ClaudeProxyTarget(url=url, api_key=TokenEncryptor().decrypt(encrypted))


def messages_endpoint(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/v1/messages"):
        return base
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def request_headers(target: ClaudeProxyTarget) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "accept": "text/event-stream",
        "anthropic-version": ANTHROPIC_VERSION,
        "x-api-key": target.api_key,
    }
    # Claude Code proxies accept either ANTHROPIC_API_KEY (x-api-key) or
    # ANTHROPIC_AUTH_TOKEN (Bearer); the first-party API takes only x-api-key.
    if urlsplit(target.url).hostname != "api.anthropic.com":
        headers["authorization"] = f"Bearer {target.api_key}"
    return headers


def usage_cost_usd(usage: ClaudeUsage) -> float:
    return (
        usage.input_tokens * _INPUT_PRICE
        + usage.cache_creation_input_tokens * _CACHE_WRITE_PRICE
        + usage.cache_read_input_tokens * _CACHE_READ_PRICE
        + usage.output_tokens * _OUTPUT_PRICE
    )


# --- Request translation -------------------------------------------------


def encode_reasoning(block: Mapping[str, Any]) -> str:
    raw = json.dumps(block, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return REASONING_PREFIX + base64.b64encode(raw).decode("ascii")


def decode_reasoning(value: JsonValue) -> dict[str, Any] | None:
    if not isinstance(value, str) or not value.startswith(REASONING_PREFIX):
        return None
    try:
        block = json.loads(base64.b64decode(value[len(REASONING_PREFIX) :], validate=True))
    except (ValueError, binascii.Error):
        return None
    if not isinstance(block, dict) or block.get("type") not in {"thinking", "redacted_thinking"}:
        return None
    return block


def is_claude_reasoning_item(item: JsonValue) -> bool:
    if not isinstance(item, dict) or item.get("type") != "reasoning":
        return False
    content = item.get("encrypted_content")
    return isinstance(content, str) and content.startswith(REASONING_PREFIX)


def strip_claude_reasoning(input_value: JsonValue) -> JsonValue:
    """Drop Claude reasoning items a non-Claude upstream could not decrypt."""
    if not isinstance(input_value, list) or not any(is_claude_reasoning_item(item) for item in input_value):
        return input_value
    return [item for item in input_value if not is_claude_reasoning_item(item)]


def _tool_id(value: JsonValue) -> str:
    text = value if isinstance(value, str) and value else f"call_{uuid.uuid4().hex}"
    return _TOOL_ID_INVALID.sub("_", text)


def _image_block(url: JsonValue) -> dict[str, Any] | None:
    if not isinstance(url, str) or not url:
        return None
    if url.startswith("data:") and "," in url:
        header, data = url.split(",", 1)
        media_type = header[5:].split(";", 1)[0] or "image/png"
        return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _content_blocks(content: JsonValue) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    if not isinstance(content, list):
        return blocks
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in {"input_text", "output_text", "text"}:
            text = part.get("text")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
        elif part_type == "refusal":
            text = part.get("refusal")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
        elif part_type == "input_image":
            image = _image_block(part.get("image_url"))
            if image is not None:
                blocks.append(image)
        elif part_type == "input_file":
            data = part.get("file_data")
            if isinstance(data, str) and data.startswith("data:application/pdf;base64,"):
                blocks.append(
                    {
                        "type": "document",
                        "source": {"type": "base64", "media_type": "application/pdf", "data": data.split(",", 1)[1]},
                    }
                )
            else:
                name = part.get("filename") or part.get("file_id") or "file"
                blocks.append({"type": "text", "text": f"[attached file omitted: {name}]"})
    return blocks


def _tool_result_content(output: JsonValue) -> Any:
    if isinstance(output, str):
        return output
    blocks = [block for block in _content_blocks(output) if block["type"] in {"text", "image"}]
    if blocks:
        return blocks
    return json.dumps(output, ensure_ascii=False) if output is not None else ""


def _text_of(content: JsonValue) -> str:
    return "\n".join(str(block["text"]) for block in _content_blocks(content) if block["type"] == "text")


def _parse_arguments(arguments: JsonValue) -> Any:
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments.strip():
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return {"arguments": arguments}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return {}


class _Transcript:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    def add(self, role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if self.messages and self.messages[-1]["role"] == role:
            self.messages[-1]["content"].extend(blocks)
        else:
            self.messages.append({"role": role, "content": list(blocks)})

    def finalize(self) -> list[dict[str, Any]]:
        """Pair every tool_use with a tool_result, as the Messages API requires."""
        fixed: list[dict[str, Any]] = []
        pending: list[str] = []
        for message in self.messages:
            content: list[dict[str, Any]] = message["content"]
            if message["role"] == "user":
                results = [block for block in content if block["type"] == "tool_result"]
                others = [block for block in content if block["type"] != "tool_result"]
                kept = [block for block in results if block["tool_use_id"] in pending]
                # A result without its call cannot be sent as a tool_result.
                others = [
                    {"type": "text", "text": f"[tool output]\n{_text_of(block['content'])}"}
                    if block["type"] == "tool_result"
                    else block
                    for block in [*[b for b in results if b not in kept], *others]
                ]
                answered = {block["tool_use_id"] for block in kept}
                missing = [
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": "Tool call was interrupted.",
                        "is_error": True,
                    }
                    for call_id in pending
                    if call_id not in answered
                ]
                pending = []
                content = [*kept, *missing, *others]
                if fixed and fixed[-1]["role"] == "user":
                    fixed[-1]["content"].extend(content)
                    continue
                fixed.append({"role": "user", "content": content})
                continue
            if pending:
                fixed.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": call_id,
                                "content": "Tool call was interrupted.",
                                "is_error": True,
                            }
                            for call_id in pending
                        ],
                    }
                )
            pending = [block["id"] for block in content if block["type"] == "tool_use"]
            fixed.append(message)
        if pending:
            fixed.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": "Tool call was interrupted.",
                            "is_error": True,
                        }
                        for call_id in pending
                    ],
                }
            )
        if fixed and fixed[0]["role"] != "user":
            fixed.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continue)"}]})
        if not fixed:
            fixed.append({"role": "user", "content": [{"type": "text", "text": "(continue)"}]})
        return fixed


def _translate_tools(tools: JsonValue) -> tuple[list[dict[str, Any]], set[str]]:
    translated: list[dict[str, Any]] = []
    custom_names: set[str] = set()
    if not isinstance(tools, list):
        return translated, custom_names
    for tool in tools:
        name = tool.get("name") if isinstance(tool, dict) else None
        if not isinstance(tool, dict) or not isinstance(name, str):
            continue
        description = tool.get("description") if isinstance(tool.get("description"), str) else ""
        if tool.get("type") == "function":
            schema = tool.get("parameters")
            translated.append(
                {
                    "name": name,
                    "description": description,
                    "input_schema": schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
                }
            )
        elif tool.get("type") == "custom":
            tool_format = tool.get("format")
            if isinstance(tool_format, dict) and isinstance(tool_format.get("definition"), str):
                syntax = tool_format.get("syntax") or "grammar"
                description = (
                    f"{description}\n\nPut the raw tool input in `input`. "
                    f"It must follow this {syntax} grammar:\n{tool_format['definition']}"
                ).strip()
            else:
                description = f"{description}\n\nPut the raw tool input in `input`.".strip()
            translated.append({"name": name, "description": description, "input_schema": _CUSTOM_INPUT_SCHEMA})
            custom_names.add(name)
    return translated, custom_names


def build_messages_request(payload: Mapping[str, Any]) -> tuple[dict[str, Any], set[str]]:
    """Translate a Responses request body into an Anthropic Messages request body."""
    system_parts: list[str] = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        system_parts.append(instructions)
    items = payload.get("input")
    if isinstance(items, str):
        items = [{"type": "message", "role": "user", "content": items}]
    transcript = _Transcript()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type", "message")
        if item_type == "message":
            role = item.get("role")
            if role in {"system", "developer"}:
                text = _text_of(item.get("content"))
                if not text:
                    continue
                if transcript.messages:
                    transcript.add("user", [{"type": "text", "text": text}])
                else:
                    system_parts.append(text)
            elif role in {"user", "assistant"}:
                blocks = _content_blocks(item.get("content"))
                if role == "assistant":
                    blocks = [block for block in blocks if block["type"] == "text"]
                transcript.add(role, blocks)
        elif item_type == "reasoning":
            block = decode_reasoning(item.get("encrypted_content"))
            if block is not None:
                transcript.add("assistant", [block])
        elif item_type == "function_call":
            transcript.add(
                "assistant",
                [
                    {
                        "type": "tool_use",
                        "id": _tool_id(item.get("call_id")),
                        "name": item.get("name") or "tool",
                        "input": _parse_arguments(item.get("arguments")),
                    }
                ],
            )
        elif item_type == "custom_tool_call":
            raw_input = item.get("input")
            transcript.add(
                "assistant",
                [
                    {
                        "type": "tool_use",
                        "id": _tool_id(item.get("call_id")),
                        "name": item.get("name") or "tool",
                        "input": {"input": raw_input if isinstance(raw_input, str) else ""},
                    }
                ],
            )
        elif item_type in {"function_call_output", "custom_tool_call_output"}:
            transcript.add(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": _tool_id(item.get("call_id")),
                        "content": _tool_result_content(item.get("output")),
                    }
                ],
            )
    tools, custom_names = _translate_tools(payload.get("tools"))
    max_tokens = payload.get("max_output_tokens")
    output_config: dict[str, Any] = {"effort": CLAUDE_EFFORT}
    body: dict[str, Any] = {
        "model": CLAUDE_MODEL,
        "max_tokens": min(max_tokens, MAX_TOKENS_CEILING)
        if isinstance(max_tokens, int) and max_tokens > 0
        else DEFAULT_MAX_TOKENS,
        "stream": True,
        "messages": transcript.finalize(),
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": output_config,
        "cache_control": {"type": "ephemeral"},
    }
    if system_parts:
        body["system"] = [{"type": "text", "text": "\n\n".join(system_parts)}]
    if tools:
        body["tools"] = tools
        tool_choice = payload.get("tool_choice")
        # Opus 5.5 rejects forced tool use; "required" and named choices run as auto.
        choice: dict[str, Any] = {"type": "none"} if tool_choice == "none" else {"type": "auto"}
        if payload.get("parallel_tool_calls") is False and choice["type"] == "auto":
            choice["disable_parallel_tool_use"] = True
        body["tool_choice"] = choice
    text_controls = payload.get("text")
    if isinstance(text_controls, dict):
        text_format = text_controls.get("format")
        if isinstance(text_format, dict) and text_format.get("type") == "json_schema":
            schema = text_format.get("schema")
            if isinstance(schema, dict):
                output_config["format"] = {"type": "json_schema", "schema": schema}
    return body, custom_names


# --- Upstream exchange ----------------------------------------------------


async def _iter_sse_payloads(response: aiohttp.ClientResponse) -> AsyncIterator[dict[str, Any]]:
    buffer = b""
    async for chunk in response.content.iter_chunked(65536):
        buffer += chunk
        while True:
            boundary = re.search(rb"\r?\n\r?\n", buffer)
            if boundary is None:
                break
            block, buffer = buffer[: boundary.start()], buffer[boundary.end() :]
            data_lines = [line[5:].lstrip() for line in block.splitlines() if line.startswith(b"data:")]
            if not data_lines:
                continue
            try:
                payload = json.loads(b"\n".join(data_lines))
            except ValueError:
                continue
            if isinstance(payload, dict):
                yield payload


def _upstream_error_message(status: int, body: bytes) -> str:
    try:
        parsed = json.loads(body)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        message = parsed["error"].get("message")
        if isinstance(message, str) and message:
            return message
    text = body.decode("utf-8", errors="replace").strip()
    return text[:500] if text else f"Claude proxy returned HTTP {status}"


@contextlib.asynccontextmanager
async def open_claude_stream(
    target: ClaudeProxyTarget, body: Mapping[str, Any]
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    """POST the Messages request; raise ``ClaudeProxyError`` on a non-2xx reply."""
    async with lease_model_source_session() as session:
        try:
            response = await session.post(
                messages_endpoint(target.url),
                json=body,
                headers=request_headers(target),
                timeout=_UPSTREAM_TIMEOUT,
            )
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise ClaudeProxyError("claude_proxy_unavailable", f"Claude proxy request failed: {exc}") from exc
        try:
            if response.status >= 400:
                raise ClaudeProxyError(
                    "claude_proxy_upstream_error",
                    _upstream_error_message(response.status, await response.read()),
                    status_code=response.status,
                )
            yield _iter_sse_payloads(response)
        finally:
            response.release()


# --- Response translation ------------------------------------------------


@dataclass(slots=True)
class ClaudeUsage:
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0

    def update(self, raw: JsonValue) -> None:
        if not isinstance(raw, dict):
            return
        for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
            value = raw.get(name)
            if isinstance(value, int) and value >= 0:
                setattr(self, name, value)

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens

    def to_responses(self) -> dict[str, Any]:
        return {
            "input_tokens": self.total_input_tokens,
            "input_tokens_details": {"cached_tokens": self.cache_read_input_tokens},
            "output_tokens": self.output_tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": self.total_input_tokens + self.output_tokens,
        }


@dataclass(slots=True)
class _Block:
    kind: str
    output_index: int
    item_id: str
    text: str = ""
    signature: str = ""
    data: str = ""
    call_id: str = ""
    name: str = ""
    summary_started: bool = False


@dataclass(slots=True)
class ResponsesBuilder:
    """Rebuilds an Anthropic Messages event stream as Responses API events."""

    model: str
    custom_tool_names: set[str] = field(default_factory=set)
    response_id: str = field(default_factory=lambda: f"resp_{uuid.uuid4().hex}")
    clock: Clock = REAL_CLOCK
    created_at: int = 0
    usage: ClaudeUsage = field(default_factory=ClaudeUsage)
    stop_reason: str | None = None
    output: list[dict[str, Any]] = field(default_factory=list)
    _blocks: dict[int, _Block] = field(default_factory=dict)
    _next_output_index: int = 0
    _sequence: int = 0
    first_output_at: float | None = None

    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = int(self.clock.time())

    def _event(self, event_type: str, **fields: JsonValue) -> dict[str, Any]:
        event: dict[str, Any] = {"type": event_type, "sequence_number": self._sequence, **fields}
        self._sequence += 1
        return event

    def response_object(self, status: str, **extra: JsonValue) -> dict[str, Any]:
        return {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created_at,
            "status": status,
            "model": self.model,
            "output": self._final_output(),
            "usage": self.usage.to_responses() if status != "in_progress" else None,
            "error": None,
            "incomplete_details": None,
            **extra,
        }

    def start(self) -> list[dict[str, Any]]:
        return [
            self._event("response.created", response=self.response_object("in_progress")),
            self._event("response.in_progress", response=self.response_object("in_progress")),
        ]

    def on_event(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        event_type = payload.get("type")
        if event_type == "message_start":
            message = payload.get("message")
            if isinstance(message, dict):
                self.usage.update(message.get("usage"))
            return []
        if event_type == "content_block_start":
            return self._block_start(payload)
        if event_type == "content_block_delta":
            return self._block_delta(payload)
        if event_type == "content_block_stop":
            return self._block_stop(payload)
        if event_type == "message_delta":
            delta = payload.get("delta")
            stop_reason = delta.get("stop_reason") if isinstance(delta, dict) else None
            if isinstance(stop_reason, str):
                self.stop_reason = stop_reason
            self.usage.update(payload.get("usage"))
            return []
        if event_type == "error":
            error = payload.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            code = error.get("type") if isinstance(error, dict) else None
            raise ClaudeProxyError(
                str(code or "claude_proxy_stream_error"), str(message or "Claude proxy stream error")
            )
        return []

    def _new_block(self, index: int, kind: str, prefix: str) -> _Block:
        block = _Block(kind=kind, output_index=self._next_output_index, item_id=f"{prefix}_{uuid.uuid4().hex}")
        self._next_output_index += 1
        self._blocks[index] = block
        if self.first_output_at is None:
            self.first_output_at = self.clock.monotonic()
        return block

    def _block_start(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        index = payload.get("index")
        content_block = payload.get("content_block")
        if not isinstance(index, int) or not isinstance(content_block, dict):
            return []
        block_type = content_block.get("type")
        if block_type == "text":
            block = self._new_block(index, "text", "msg")
            item = {"id": block.item_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []}
            return [
                self._event("response.output_item.added", output_index=block.output_index, item=item),
                self._event(
                    "response.content_part.added",
                    item_id=block.item_id,
                    output_index=block.output_index,
                    content_index=0,
                    part={"type": "output_text", "text": "", "annotations": []},
                ),
            ]
        if block_type in {"thinking", "redacted_thinking"}:
            block = self._new_block(index, block_type, "rs")
            if block_type == "redacted_thinking":
                block.data = str(content_block.get("data") or "")
            else:
                block.text = str(content_block.get("thinking") or "")
                block.signature = str(content_block.get("signature") or "")
            item = {"id": block.item_id, "type": "reasoning", "summary": []}
            return [self._event("response.output_item.added", output_index=block.output_index, item=item)]
        if block_type == "tool_use":
            name = str(content_block.get("name") or "")
            custom = name in self.custom_tool_names
            block = self._new_block(index, "custom" if custom else "function", "ctc" if custom else "fc")
            block.name = name
            block.call_id = str(content_block.get("id") or f"call_{uuid.uuid4().hex}")
            if custom:
                item = {
                    "id": block.item_id,
                    "type": "custom_tool_call",
                    "status": "in_progress",
                    "call_id": block.call_id,
                    "name": name,
                    "input": "",
                }
            else:
                item = {
                    "id": block.item_id,
                    "type": "function_call",
                    "status": "in_progress",
                    "call_id": block.call_id,
                    "name": name,
                    "arguments": "",
                }
            return [self._event("response.output_item.added", output_index=block.output_index, item=item)]
        return []

    def _block_delta(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        index = payload.get("index")
        delta = payload.get("delta")
        block = self._blocks.get(index) if isinstance(index, int) else None
        if block is None or not isinstance(delta, dict):
            return []
        delta_type = delta.get("type")
        if delta_type == "text_delta" and block.kind == "text":
            text = str(delta.get("text") or "")
            block.text += text
            return [
                self._event(
                    "response.output_text.delta",
                    item_id=block.item_id,
                    output_index=block.output_index,
                    content_index=0,
                    delta=text,
                )
            ]
        if delta_type == "thinking_delta" and block.kind == "thinking":
            text = str(delta.get("thinking") or "")
            block.text += text
            events: list[dict[str, Any]] = []
            if not block.summary_started:
                block.summary_started = True
                events.append(
                    self._event(
                        "response.reasoning_summary_part.added",
                        item_id=block.item_id,
                        output_index=block.output_index,
                        summary_index=0,
                        part={"type": "summary_text", "text": ""},
                    )
                )
            events.append(
                self._event(
                    "response.reasoning_summary_text.delta",
                    item_id=block.item_id,
                    output_index=block.output_index,
                    summary_index=0,
                    delta=text,
                )
            )
            return events
        if delta_type == "signature_delta" and block.kind == "thinking":
            block.signature += str(delta.get("signature") or "")
            return []
        if delta_type == "input_json_delta" and block.kind in {"function", "custom"}:
            partial = str(delta.get("partial_json") or "")
            block.text += partial
            if block.kind == "function" and partial:
                return [
                    self._event(
                        "response.function_call_arguments.delta",
                        item_id=block.item_id,
                        output_index=block.output_index,
                        delta=partial,
                    )
                ]
        return []

    def _block_stop(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        index = payload.get("index")
        block = self._blocks.pop(index, None) if isinstance(index, int) else None
        if block is None:
            return []
        events: list[dict[str, Any]] = []
        item: dict[str, Any]
        if block.kind == "text":
            part = {"type": "output_text", "text": block.text, "annotations": []}
            events.append(
                self._event(
                    "response.output_text.done",
                    item_id=block.item_id,
                    output_index=block.output_index,
                    content_index=0,
                    text=block.text,
                )
            )
            events.append(
                self._event(
                    "response.content_part.done",
                    item_id=block.item_id,
                    output_index=block.output_index,
                    content_index=0,
                    part=part,
                )
            )
            item = {
                "id": block.item_id,
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [part],
            }
        elif block.kind in {"thinking", "redacted_thinking"}:
            summary: list[Any] = []
            if block.kind == "thinking":
                anthropic_block: dict[str, Any] = {
                    "type": "thinking",
                    "thinking": block.text,
                    "signature": block.signature,
                }
                if block.text:
                    summary_part = {"type": "summary_text", "text": block.text}
                    summary.append(summary_part)
                    events.append(
                        self._event(
                            "response.reasoning_summary_text.done",
                            item_id=block.item_id,
                            output_index=block.output_index,
                            summary_index=0,
                            text=block.text,
                        )
                    )
                    events.append(
                        self._event(
                            "response.reasoning_summary_part.done",
                            item_id=block.item_id,
                            output_index=block.output_index,
                            summary_index=0,
                            part=summary_part,
                        )
                    )
            else:
                anthropic_block = {"type": "redacted_thinking", "data": block.data}
            item = {
                "id": block.item_id,
                "type": "reasoning",
                "summary": summary,
                "encrypted_content": encode_reasoning(anthropic_block),
            }
        elif block.kind == "function":
            arguments = block.text or "{}"
            events.append(
                self._event(
                    "response.function_call_arguments.done",
                    item_id=block.item_id,
                    output_index=block.output_index,
                    arguments=arguments,
                )
            )
            item = {
                "id": block.item_id,
                "type": "function_call",
                "status": "completed",
                "call_id": block.call_id,
                "name": block.name,
                "arguments": arguments,
            }
        else:
            parsed = _parse_arguments(block.text)
            raw_input = parsed.get("input") if isinstance(parsed, dict) else None
            item = {
                "id": block.item_id,
                "type": "custom_tool_call",
                "status": "completed",
                "call_id": block.call_id,
                "name": block.name,
                "input": raw_input if isinstance(raw_input, str) else json.dumps(parsed, ensure_ascii=False),
            }
        self.output.append({**item, "_output_index": block.output_index})
        events.append(self._event("response.output_item.done", output_index=block.output_index, item=item))
        return events

    def _final_output(self) -> list[dict[str, Any]]:
        ordered = sorted(self.output, key=lambda item: item["_output_index"])
        return [{key: value for key, value in item.items() if key != "_output_index"} for item in ordered]

    def final_response(self) -> dict[str, Any]:
        incomplete = self.stop_reason == "max_tokens"
        response = self.response_object("incomplete" if incomplete else "completed")
        if incomplete:
            response["incomplete_details"] = {"reason": "max_output_tokens"}
        return response

    def finish(self) -> dict[str, Any]:
        response = self.final_response()
        event_type = "response.incomplete" if response["status"] == "incomplete" else "response.completed"
        return self._event(event_type, response=response)

    def fail(self, code: str, message: str) -> dict[str, Any]:
        response = self.response_object("failed")
        response["error"] = {"code": code, "message": message}
        return self._event("response.failed", response=response)


def sse_frame(event: Mapping[str, Any]) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n"
