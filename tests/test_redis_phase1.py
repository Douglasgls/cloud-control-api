import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.blacklist import JWTBlacklistService
from app.auth.jwt import create_access_token, create_agent_access_token, decode_access_token
from app.core.config import get_settings
from app.core.rate_limit import RateLimiter
from app.core.redis import reset_redis_client_override, set_redis_client_override
from app.db.database import get_db
from app.main import app
from app.models.base import Base
from app.realtime.connection_manager import ConnectionManager
from app.realtime.dispatcher import Dispatcher
from app.realtime.handlers.heartbeat import HeartbeatHandler
from app.realtime.manager import RealtimeManager
from app.realtime.models import Connection
from app.realtime.protocol import WebSocketMessage
from app.services.agent_presence_service import AgentPresenceService


class FakeRedis:
    """Fake Redis em memória com suporte a TTL simulável para testes determinísticos."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}
        self._expires_at: dict[str, float] = {}
        self._now: float = 1_000_000.0

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def _purge_if_expired(self, key: str) -> None:
        exp = self._expires_at.get(key)
        if exp is not None and self._now >= exp:
            self._store.pop(key, None)
            self._expires_at.pop(key, None)

    def setex(self, key: str, time: int, value: str) -> bool:
        self._store[key] = str(value)
        self._expires_at[key] = self._now + int(time)
        return True

    def get(self, key: str) -> str | None:
        self._purge_if_expired(key)
        return self._store.get(key)

    def exists(self, key: str) -> int:
        self._purge_if_expired(key)
        return 1 if key in self._store else 0

    def delete(self, key: str) -> int:
        self._purge_if_expired(key)
        existed = key in self._store
        self._store.pop(key, None)
        self._expires_at.pop(key, None)
        return 1 if existed else 0

    def incr(self, key: str) -> int:
        self._purge_if_expired(key)
        val = int(self._store.get(key, "0")) + 1
        self._store[key] = str(val)
        return val

    def expire(self, key: str, seconds: int) -> bool:
        self._purge_if_expired(key)
        if key not in self._store:
            return False
        self._expires_at[key] = self._now + int(seconds)
        return True

    def ttl(self, key: str) -> int:
        self._purge_if_expired(key)
        if key not in self._store:
            return -2
        if key not in self._expires_at:
            return -1
        return max(0, int(self._expires_at[key] - self._now))


class FailingRedis:
    """Simula Redis fora do ar para validar comportamento fail-open."""

    def __getattr__(self, name: str):
        def _fail(*args, **kwargs):
            raise ConnectionError("Redis connection refused")

        return _fail


@pytest.fixture
def fake_redis():
    client = FakeRedis()
    set_redis_client_override(client)
    yield client
    reset_redis_client_override()


@pytest.fixture
def api_client(fake_redis):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


# ------------------------------------------------------------------------------
# 1. JWT jti + Blacklist + Logout
# ------------------------------------------------------------------------------


def test_jwt_tokens_include_unique_jti():
    t1 = create_access_token(subject="1")
    t2 = create_access_token(subject="1")
    a1 = create_agent_access_token(environment_id="env-1", user_id=1)

    p1 = decode_access_token(t1)
    p2 = decode_access_token(t2)
    pa = decode_access_token(a1)

    assert p1.get("jti")
    assert p2.get("jti")
    assert p1["jti"] != p2["jti"]
    assert pa.get("jti")


def test_jwt_blacklist_revokes_with_remaining_ttl_and_expires(fake_redis):
    service = JWTBlacklistService(fake_redis)
    exp = datetime.now(timezone.utc) + timedelta(seconds=120)

    assert service.is_revoked("jti-abc") is False
    assert service.revoke_token("jti-abc", exp) is True
    assert service.is_revoked("jti-abc") is True

    ttl = fake_redis.ttl("jwt:blacklist:jti-abc")
    assert 100 <= ttl <= 120

    fake_redis.advance(125)
    assert service.is_revoked("jti-abc") is False


def test_jwt_blacklist_fail_open_when_redis_down():
    service = JWTBlacklistService(FailingRedis())
    exp = datetime.now(timezone.utc) + timedelta(seconds=60)
    assert service.revoke_token("jti-fail", exp) is False
    assert service.is_revoked("jti-fail") is False


def test_logout_endpoint_revokes_token_immediately(api_client):
    reg = api_client.post(
        "/api/auth/register",
        json={"name": "Douglas", "email": "douglas@example.com", "password": "Password123!"},
        headers={"X-Real-IP": "10.0.0.1"},
    )
    assert reg.status_code == 201

    login = api_client.post(
        "/api/auth/login",
        json={"email": "douglas@example.com", "password": "Password123!"},
        headers={"X-Real-IP": "10.0.0.1"},
    )
    assert login.status_code == 200
    token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Token válido antes do logout
    env_before = api_client.get("/api/environments", headers=headers)
    assert env_before.status_code == 200

    # Executa logout
    logout_resp = api_client.post("/api/auth/logout", headers=headers)
    assert logout_resp.status_code == 200

    # Mesmo token deve ser rejeitado imediatamente após o logout
    env_after = api_client.get("/api/environments", headers=headers)
    assert env_after.status_code == 401

    # Repetir logout com token já revogado também retorna 401
    logout_again = api_client.post("/api/auth/logout", headers=headers)
    assert logout_again.status_code == 401


# ------------------------------------------------------------------------------
# 2. Rate Limiting Distribuído (INCR + EXPIRE)
# ------------------------------------------------------------------------------


def test_rate_limiter_enforces_limit_and_resets_after_window(fake_redis):
    limiter = RateLimiter(fake_redis)

    for _ in range(3):
        allowed, _ = limiter.check("auth", "192.168.1.10", max_requests=3, window_seconds=60)
        assert allowed is True

    allowed, retry_after = limiter.check("auth", "192.168.1.10", max_requests=3, window_seconds=60)
    assert allowed is False
    assert 1 <= retry_after <= 60

    # Outro IP não é afetado
    other_allowed, _ = limiter.check("auth", "192.168.1.11", max_requests=3, window_seconds=60)
    assert other_allowed is True

    # Após expirar a janela, volta a permitir
    fake_redis.advance(61)
    allowed_after, _ = limiter.check("auth", "192.168.1.10", max_requests=3, window_seconds=60)
    assert allowed_after is True


def test_rate_limiter_fail_open_when_redis_down():
    limiter = RateLimiter(FailingRedis())
    allowed, retry_after = limiter.check("auth", "1.2.3.4", max_requests=1, window_seconds=60)
    assert allowed is True
    assert retry_after == 0


def test_auth_login_returns_429_when_rate_limit_exceeded(api_client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_auth_max_requests", 2)
    monkeypatch.setattr(settings, "rate_limit_auth_window_seconds", 60)

    headers = {"X-Real-IP": "203.0.113.50"}
    r1 = api_client.post("/api/auth/login", json={"email": "a@b.com", "password": "wrong"}, headers=headers)
    r2 = api_client.post("/api/auth/login", json={"email": "a@b.com", "password": "wrong"}, headers=headers)
    r3 = api_client.post("/api/auth/login", json={"email": "a@b.com", "password": "wrong"}, headers=headers)

    assert r1.status_code == 401
    assert r2.status_code == 401
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1


def test_rate_limit_cannot_be_bypassed_with_spoofed_x_forwarded_for(api_client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_auth_max_requests", 2)
    monkeypatch.setattr(settings, "rate_limit_auth_window_seconds", 60)

    r1 = api_client.post(
        "/api/auth/login",
        json={"email": "a@b.com", "password": "wrong"},
        headers={"X-Real-IP": "203.0.113.99", "X-Forwarded-For": "1.1.1.1"},
    )
    r2 = api_client.post(
        "/api/auth/login",
        json={"email": "a@b.com", "password": "wrong"},
        headers={"X-Real-IP": "203.0.113.99", "X-Forwarded-For": "2.2.2.2"},
    )
    r3 = api_client.post(
        "/api/auth/login",
        json={"email": "a@b.com", "password": "wrong"},
        headers={"X-Real-IP": "203.0.113.99", "X-Forwarded-For": "3.3.3.3"},
    )

    assert r1.status_code == 401
    assert r2.status_code == 401
    assert r3.status_code == 429


def test_agent_auth_returns_429_when_rate_limit_exceeded(api_client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_auth_max_requests", 2)
    monkeypatch.setattr(settings, "rate_limit_auth_window_seconds", 60)

    headers = {"X-Real-IP": "198.51.100.77"}
    payload = {"environment_token": "env-tok-invalid"}

    r1 = api_client.post("/api/agent/auth", json=payload, headers=headers)
    r2 = api_client.post("/api/agent/auth", json=payload, headers=headers)
    r3 = api_client.post("/api/agent/auth", json=payload, headers=headers)

    assert r1.status_code == 401
    assert r2.status_code == 401
    assert r3.status_code == 429


def test_client_connect_returns_429_when_rate_limit_exceeded(api_client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_client_max_requests", 2)
    monkeypatch.setattr(settings, "rate_limit_client_window_seconds", 60)

    headers = {"X-Real-IP": "198.51.100.25"}
    payload = {"access_token": "tok_invalid"}

    r1 = api_client.post("/api/client/connect", json=payload, headers=headers)
    r2 = api_client.post("/api/client/connect", json=payload, headers=headers)
    r3 = api_client.post("/api/client/connect", json=payload, headers=headers)

    assert r1.status_code == 401
    assert r2.status_code == 401
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1


# ------------------------------------------------------------------------------
# 3. Presença e Heartbeat de Agentes com TTL no Redis
# ------------------------------------------------------------------------------


def test_agent_presence_service_ttl_and_offline(fake_redis):
    service = AgentPresenceService(fake_redis)
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)

    assert service.is_online("env-42") is False
    assert service.mark_online("env-42", last_ping=now, ttl_seconds=90) is True
    assert service.is_online("env-42") is True
    assert service.get_last_heartbeat("env-42") == now

    # Expira após TTL sem renovação
    fake_redis.advance(91)
    assert service.is_online("env-42") is False
    assert service.get_last_heartbeat("env-42") is None

    # Marca online e depois remove explicitamente no disconnect
    assert service.mark_online("env-42", last_ping=now, ttl_seconds=90) is True
    assert service.mark_offline("env-42") is True
    assert service.is_online("env-42") is False


def test_agent_presence_service_fail_open_when_redis_down():
    service = AgentPresenceService(FailingRedis())
    assert service.mark_online("env-99") is False
    assert service.is_online("env-99") is None
    assert service.get_last_heartbeat("env-99") is None


def test_heartbeat_handler_refreshes_redis_presence(fake_redis):
    ws = MagicMock()
    ws.send_text = AsyncMock()
    now = datetime.now(timezone.utc)
    conn = Connection(
        environment_id="env-hb-1",
        user_id=1,
        connected_at=now,
        last_heartbeat=now,
        websocket=ws,
    )
    msg = WebSocketMessage(request_id="req-1", type="heartbeat", origin="agent", payload={})

    asyncio.run(HeartbeatHandler.handle(conn, msg))

    assert AgentPresenceService(fake_redis).is_online("env-hb-1") is True
    ws.send_text.assert_awaited_once()
    sent = json.loads(ws.send_text.call_args.args[0])
    assert sent["type"] == "heartbeat.response"
    assert sent["success"] is True


def test_realtime_manager_offloads_heartbeat_writes_to_redis(fake_redis):
    from fastapi import WebSocketDisconnect

    cm = ConnectionManager()
    dispatcher = Dispatcher()
    dispatcher.register("heartbeat", HeartbeatHandler.handle)
    manager = RealtimeManager(cm, dispatcher)

    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_text = AsyncMock()
    hb_msg = json.dumps({"request_id": "hb-1", "type": "heartbeat", "origin": "agent", "payload": {}})
    ws.receive_text = AsyncMock(side_effect=[hb_msg, hb_msg, WebSocketDisconnect()])

    with (
        patch.object(manager, "_update_environment_status") as mock_db_update,
        patch.object(manager, "trigger_environment_sync"),
    ):
        asyncio.run(manager.start(ws, environment_id="env-rt-1", user_id=7))

    # Postgres atualizado APENAS no connect (True) e no disconnect (False), NÃO nos 2 heartbeats!
    assert mock_db_update.call_count == 2
    assert mock_db_update.call_args_list[0].kwargs["is_online"] is True
    assert mock_db_update.call_args_list[1].kwargs["is_online"] is False
    # Após disconnect, chave de presença foi removida do Redis
    assert AgentPresenceService(fake_redis).is_online("env-rt-1") is False
