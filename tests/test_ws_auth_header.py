import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import WebSocketException, status
from fastapi.testclient import TestClient

from app.auth.jwt import create_agent_access_token
from app.main import app
from app.realtime.websocket import get_token


def _fake_ws(headers: dict[str, str] | None = None):
    return SimpleNamespace(headers=headers or {})


def test_get_token_extracts_bearer_header():
    ws = _fake_ws({"authorization": "Bearer my-jwt-token"})
    result = asyncio.run(get_token(ws, token=None))
    assert result == "my-jwt-token"


def test_get_token_prefers_header_over_query():
    ws = _fake_ws({"authorization": "Bearer header-jwt"})
    result = asyncio.run(get_token(ws, token="query-jwt"))
    assert result == "header-jwt"


def test_get_token_rejects_malformed_authorization_header():
    ws = _fake_ws({"authorization": "Basic abc123"})
    with pytest.raises(WebSocketException) as exc:
        asyncio.run(get_token(ws, token="fallback-should-not-bypass"))
    assert exc.value.code == status.WS_1008_POLICY_VIOLATION


def test_get_token_allows_deprecated_query_fallback_with_warning(caplog):
    ws = _fake_ws({})
    with caplog.at_level("WARNING"):
        result = asyncio.run(get_token(ws, token="legacy-query-jwt"))
    assert result == "legacy-query-jwt"
    assert "deprecated '?token='" in caplog.text


def test_get_token_rejects_missing_credentials():
    ws = _fake_ws({})
    with pytest.raises(WebSocketException) as exc:
        asyncio.run(get_token(ws, token=None))
    assert exc.value.code == status.WS_1008_POLICY_VIOLATION


def test_websocket_agent_endpoint_accepts_authorization_bearer_header():
    agent_jwt = create_agent_access_token(environment_id="env-ws-1", user_id=42)

    async def fake_start(websocket, environment_id, user_id):
        await websocket.accept()
        await websocket.send_json({"env": environment_id, "user_id": user_id})
        await websocket.close()

    with patch("app.realtime.websocket.realtime_manager.start", new=AsyncMock(side_effect=fake_start)):
        with TestClient(app) as client:
            with client.websocket_connect(
                "/api/ws/agent",
                headers={"Authorization": f"Bearer {agent_jwt}"},
            ) as ws:
                data = ws.receive_json()

    assert data == {"env": "env-ws-1", "user_id": 42}
