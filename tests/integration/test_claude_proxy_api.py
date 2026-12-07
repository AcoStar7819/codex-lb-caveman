from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient, WebSocketDenialResponse

import app.modules.proxy.api as proxy_api
from app.db.models import RequestLog
from app.db.session import SessionLocal
from app.modules.proxy.claude_proxy import CLAUDE_MODEL, ClaudeProxyError

pytestmark = pytest.mark.integration


def _anthropic_events() -> list[dict[str, object]]:
    return [
        {"type": "message_start", "message": {"usage": {"input_tokens": 12, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi from Claude"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_9", "name": "shell", "input": {}},
        },
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]


async def _enabled_key(async_client) -> tuple[str, str]:
    await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    created = await async_client.post("/api/api-keys/", json={"name": "claude", "claudeProxyEnabled": True})
    assert created.status_code == 200
    data = created.json()
    assert data["claudeProxyEnabled"] is True
    return data["id"], data["key"]


def _codex_body(stream: bool) -> dict[str, object]:
    return {
        "model": "gpt-5.5",
        "instructions": "be brief",
        "reasoning": {"effort": "xhigh"},
        "stream": stream,
        "tools": [{"type": "function", "name": "shell", "parameters": {"type": "object"}}],
        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
    }


async def test_claude_proxy_settings_never_return_the_key(async_client):
    initial = await async_client.get("/api/settings/claude-proxy")
    assert initial.json() == {"url": None, "apiKeyConfigured": False}
    saved = await async_client.put(
        "/api/settings/claude-proxy", json={"url": "https://claude.example/", "apiKey": "sk-secret"}
    )
    assert saved.status_code == 200
    assert saved.json() == {"url": "https://claude.example", "apiKeyConfigured": True}
    assert "sk-secret" not in (await async_client.get("/api/settings/claude-proxy")).text
    kept = await async_client.put("/api/settings/claude-proxy", json={"url": "https://other.example"})
    assert kept.json() == {"url": "https://other.example", "apiKeyConfigured": True}
    cleared = await async_client.put("/api/settings/claude-proxy", json={"apiKey": ""})
    assert cleared.json()["apiKeyConfigured"] is False


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
async def test_claude_proxy_key_routes_responses_through_anthropic(async_client, monkeypatch, path):
    key_id, key = await _enabled_key(async_client)
    headers = {"Authorization": f"Bearer {key}"}

    missing = await async_client.post(path, headers=headers, json=_codex_body(True))
    assert missing.status_code == 503
    assert missing.json()["error"]["code"] == "claude_proxy_not_configured"

    await async_client.put("/api/settings/claude-proxy", json={"url": "https://claude.example", "apiKey": "sk-up"})
    seen: list[tuple[str, str, dict[str, object]]] = []

    @asynccontextmanager
    async def fake_open(target, body):
        seen.append((target.url, target.api_key, body))

        async def events():
            for event in _anthropic_events():
                yield event

        yield events()

    monkeypatch.setattr(proxy_api, "open_claude_stream", fake_open)

    streamed = await async_client.post(path, headers=headers, json=_codex_body(True))
    assert streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("text/event-stream")
    frames = [json.loads(line[6:]) for line in streamed.text.splitlines() if line.startswith("data: ")]
    assert frames[0]["type"] == "response.created"
    assert frames[-1]["type"] == "response.completed"
    output = frames[-1]["response"]["output"]
    assert output[0]["content"][0]["text"] == "Hi from Claude"
    assert output[1]["type"] == "function_call" and output[1]["call_id"] == "toolu_9"
    url, api_key, body = seen[-1]
    assert (url, api_key) == ("https://claude.example", "sk-up")
    assert body["model"] == CLAUDE_MODEL
    assert body["output_config"] == {"effort": "medium"}

    collected = await async_client.post(path, headers=headers, json=_codex_body(False))
    assert collected.status_code == 200
    assert collected.json()["status"] == "completed"
    assert collected.json()["usage"]["output_tokens"] == 5

    async with SessionLocal() as session:
        logs = (await session.execute(select(RequestLog).where(RequestLog.api_key_id == key_id))).scalars().all()
    assert {log.model for log in logs} == {CLAUDE_MODEL}
    assert {log.source for log in logs} == {"claude_proxy"}
    assert all(log.status == "success" for log in logs if log.input_tokens is not None)

    @asynccontextmanager
    async def failing_open(target, body):
        raise ClaudeProxyError("claude_proxy_upstream_error", "overloaded", status_code=529)
        yield  # pragma: no cover

    monkeypatch.setattr(proxy_api, "open_claude_stream", failing_open)
    failed = await async_client.post(path, headers=headers, json=_codex_body(True))
    assert failed.status_code == 529
    assert failed.json()["error"]["code"] == "claude_proxy_upstream_error"


async def test_disabled_key_does_not_route_to_claude(async_client, monkeypatch):
    await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    created = await async_client.post("/api/api-keys/", json={"name": "plain"})
    assert created.json()["claudeProxyEnabled"] is False
    updated = await async_client.patch(f"/api/api-keys/{created.json()['id']}", json={"name": "renamed"})
    assert updated.json()["claudeProxyEnabled"] is False

    async def unexpected(*args, **kwargs):
        raise AssertionError("claude proxy must not be used")

    monkeypatch.setattr(proxy_api, "_claude_proxy_responses", unexpected)
    response = await async_client.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {created.json()['key']}"},
        json=_codex_body(False),
    )
    assert response.status_code != 500


def test_claude_proxy_key_websocket_is_refused_with_426(app_instance, monkeypatch):
    from tests.integration.test_proxy_websocket_responses import _capability_test_api_key

    key_data = replace(_capability_test_api_key("claude-ws"), claude_proxy_enabled=True)

    async def allow(_authorization: str | None, *, request: object | None = None):
        return key_data

    monkeypatch.setattr(proxy_api, "validate_proxy_api_key_authorization", allow)
    with TestClient(app_instance) as client:
        for path in ("/backend-api/codex/responses", "/v1/responses"):
            with pytest.raises(WebSocketDenialResponse) as denial:
                with client.websocket_connect(path, headers={"Authorization": "Bearer sk-x"}):
                    pass
            assert denial.value.status_code == 426
