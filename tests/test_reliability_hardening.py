import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.redis import reset_redis_client_override, set_redis_client_override
from app.main import app
from app.realtime.connection_manager import ConnectionManager
from app.realtime.dispatcher import Dispatcher
from app.realtime.manager import RealtimeManager
from app.realtime.models import Connection
from app.worker.tasks import garbage_collect_headscale_cron


def _make_conn(env_id: str) -> Connection:
    now = datetime.now(timezone.utc)
    return Connection(
        environment_id=env_id,
        user_id=1,
        connected_at=now,
        last_heartbeat=now,
        websocket=MagicMock(),
    )


def test_connection_manager_disconnect_does_not_drop_newer_reconnection():
    cm = ConnectionManager()
    old_conn = _make_conn("env-1")
    new_conn = _make_conn("env-1")

    cm.connect(old_conn)
    cm.connect(new_conn)

    # Desconexão tardia do socket antigo NÃO pode derrubar a conexão nova
    assert cm.disconnect("env-1", connection=old_conn) is False
    assert cm.active_connections.get("env-1") is new_conn

    # Desconexão da conexão atual remove normalmente
    assert cm.disconnect("env-1", connection=new_conn) is True
    assert cm.is_connected("env-1") is False


def test_realtime_manager_marks_offline_on_unexpected_websocket_error():
    async def _run():
        cm = ConnectionManager()
        manager = RealtimeManager(cm, Dispatcher())

        ws = MagicMock()
        ws.accept = AsyncMock()
        ws.receive_text = AsyncMock(side_effect=RuntimeError("unexpected socket reset"))

        status_updates: list[tuple[str, bool]] = []

        def fake_update_status(env_id, is_online, last_ping=None):
            status_updates.append((env_id, is_online))

        manager._update_environment_status = fake_update_status
        manager.trigger_environment_sync = MagicMock()

        with patch("app.realtime.manager.AgentPresenceService") as mock_presence:
            await manager.start(ws, environment_id="env-err-1", user_id=7)

        assert cm.is_connected("env-err-1") is False
        assert ("env-err-1", True) in status_updates
        assert ("env-err-1", False) in status_updates
        mock_presence.return_value.mark_offline.assert_called_once_with("env-err-1")

    asyncio.run(_run())


def test_realtime_manager_coalesces_concurrent_syncs_per_environment():
    async def _run():
        cm = ConnectionManager()
        manager = RealtimeManager(cm, Dispatcher())
        conn = _make_conn("env-sync-1")
        cm.connect(conn)

        active_count = 0
        max_concurrent = 0
        total_runs = 0
        started_first = asyncio.Event()
        release_first = asyncio.Event()

        async def fake_sync(c):
            nonlocal active_count, max_concurrent, total_runs
            active_count += 1
            max_concurrent = max(max_concurrent, active_count)
            total_runs += 1
            if total_runs == 1:
                started_first.set()
                await release_first.wait()
            active_count -= 1

        manager._sync_environment = fake_sync

        manager.trigger_environment_sync(conn)
        await started_first.wait()

        # Dispara 3 eventos concorrentes enquanto o 1º sync ainda está rodando
        manager.trigger_environment_sync(conn)
        manager.trigger_environment_sync(conn)
        manager.trigger_environment_sync(conn)

        release_first.set()
        await asyncio.sleep(0.05)

        assert max_concurrent == 1
        assert total_runs == 2

    asyncio.run(_run())


def test_garbage_collect_cron_also_reconciles_headscale_acl():
    fake_db = MagicMock()
    fake_cm = MagicMock()
    fake_cm.__enter__.return_value = fake_db
    fake_cm.__exit__.return_value = False

    with (
        patch("app.worker.tasks.SessionLocal", return_value=fake_cm),
        patch("app.worker.tasks.HeadscaleGarbageCollectorService") as mock_gc,
        patch("app.services.headscale.policy_service.HeadscalePolicyService") as mock_policy,
    ):
        mock_gc.return_value.collect.return_value = {"deleted_nodes": 1}
        mock_policy.return_value.sync_policy.return_value = {"synced": True, "rules": 2}

        result = asyncio.run(garbage_collect_headscale_cron({}))

    assert result["deleted_nodes"] == 1
    assert result["acl_synced"] is True
    mock_policy.return_value.sync_policy.assert_called_once()


def test_network_endpoints_enforces_client_rate_limit(monkeypatch):
    class _CounterRedis:
        def __init__(self) -> None:
            self._store: dict[str, int] = {}

        def incr(self, key: str) -> int:
            self._store[key] = self._store.get(key, 0) + 1
            return self._store[key]

        def expire(self, key: str, time: int) -> bool:
            return True

        def ttl(self, key: str) -> int:
            return 60

    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_client_max_requests", 2)
    monkeypatch.setattr(settings, "rate_limit_client_window_seconds", 60)

    set_redis_client_override(_CounterRedis())
    try:
        with TestClient(app) as client:
            headers = {"X-Real-IP": "198.51.100.200"}
            r1 = client.get("/api/network/endpoints", headers=headers)
            r2 = client.get("/api/network/endpoints", headers=headers)
            r3 = client.get("/api/network/endpoints", headers=headers)
    finally:
        reset_redis_client_override()

    assert r1.status_code == 401
    assert r2.status_code == 401
    assert r3.status_code == 429


def test_realtime_manager_syncs_new_connection_when_agent_reconnects_mid_sync():
    async def _run():
        cm = ConnectionManager()
        manager = RealtimeManager(cm, Dispatcher())
        conn_old = _make_conn("env-reconn-1")
        conn_new = _make_conn("env-reconn-1")
        cm.connect(conn_old)

        synced_conns: list[Connection] = []
        started_old = asyncio.Event()
        release_old = asyncio.Event()

        async def fake_sync(c: Connection):
            synced_conns.append(c)
            if c is conn_old:
                started_old.set()
                await release_old.wait()

        manager._sync_environment = fake_sync

        manager.trigger_environment_sync(conn_old)
        await started_old.wait()

        # Agente reconecta enquanto o sync antigo ainda segura o lock
        cm.connect(conn_new)
        manager.trigger_environment_sync(conn_new)

        release_old.set()
        await asyncio.sleep(0.05)

        assert synced_conns == [conn_old, conn_new]

    asyncio.run(_run())


def test_connection_request_times_out_and_cleans_pending_requests():
    async def _run():
        ws = MagicMock()
        ws.send_text = AsyncMock()
        conn = Connection(
            environment_id="env-timeout",
            user_id=1,
            connected_at=datetime.now(timezone.utc),
            last_heartbeat=datetime.now(timezone.utc),
            websocket=ws,
        )
        try:
            await conn.request("environment.sync", {}, timeout=0.05)
            assert False, "Expected TimeoutError"
        except asyncio.TimeoutError:
            pass
        assert conn.pending_requests == {}

    asyncio.run(_run())


def test_preauthkey_expire_finds_key_by_key_name_and_marks_used():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models.base import Base
    from app.models.environment import Environment
    from app.models.headscale_preauth_key import HeadscalePreAuthKey
    from app.models.headscale_user import HeadscaleUser
    from app.models.user import User
    from app.services.headscale.preauthkey_service import HeadscalePreAuthKeyService

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()

    user = User(name="Admin", email="a@test.com", password_hash="h")
    db.add(user)
    db.flush()
    env = Environment(id="env-pk", user_id=user.id, name="env", environment_token_hash="eh")
    db.add(env)
    db.flush()
    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="1", name="env_env-pk")
    db.add(hs_user)
    db.flush()
    db_key = HeadscalePreAuthKey(
        headscale_user_id=hs_user.id,
        headscale_key_id="42",
        key_name="hskey_secret_raw_value",
        used=False,
    )
    db.add(db_key)
    db.commit()

    fake_client = MagicMock()
    svc = HeadscalePreAuthKeyService(db, client=fake_client)
    svc.expire("env_env-pk", "hskey_secret_raw_value")

    db.refresh(db_key)
    assert db_key.used is True
    fake_client.expire_preauth_key.assert_called_once_with("env_env-pk", "hskey_secret_raw_value")
    db.close()
