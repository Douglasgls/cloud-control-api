import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from arq import Retry
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.integrations.headscale.exceptions import HeadscaleNotFoundError
from app.models.access_token import AccessToken
from app.models.base import Base
from app.models.connection import Connection
from app.models.connection_status import ConnectionStatus
from app.models.environment import Environment
from app.models.headscale_node import HeadscaleNode
from app.models.headscale_preauth_key import HeadscalePreAuthKey
from app.models.headscale_user import HeadscaleUser
from app.models.published_container import PublishedContainer
from app.models.user import User
from app.services.client_connection_service import ClientConnectionService
from app.services.environment_service import EnvironmentService
from app.worker.queue import (
    TaskQueueService,
    parse_redis_settings,
    reset_enqueue_override,
    set_enqueue_override,
)
from app.worker.settings import WorkerSettings
from app.worker.tasks import cleanup_headscale_environment, expire_connection_job


@pytest.fixture
def sqlite_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    yield TestingSessionLocal
    Base.metadata.drop_all(bind=engine)


@pytest.fixture(autouse=True)
def cleanup_queue_override():
    yield
    reset_enqueue_override()


# ------------------------------------------------------------------------------
# 1. RedisSettings & TaskQueueService
# ------------------------------------------------------------------------------


def test_parse_redis_settings_variants():
    s1 = parse_redis_settings("redis://redis:6379/0")
    assert s1.host == "redis"
    assert s1.port == 6379
    assert s1.database == 0
    assert s1.password is None
    assert s1.ssl is False

    s2 = parse_redis_settings("rediss://:s3cr3t@cache.internal:6380/2")
    assert s2.host == "cache.internal"
    assert s2.port == 6380
    assert s2.database == 2
    assert s2.password == "s3cr3t"
    assert s2.ssl is True


def test_task_queue_returns_false_when_disabled_or_no_redis_url(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "redis_url", "")
    assert TaskQueueService().enqueue_sync("cleanup_headscale_environment", "env-1", "u1") is False

    monkeypatch.setattr(settings, "redis_url", "redis://localhost:6379/0")
    monkeypatch.setattr(settings, "arq_worker_enabled", False)
    assert TaskQueueService().enqueue_sync("cleanup_headscale_environment", "env-1", "u1") is False


def test_worker_settings_registers_functions_and_crons():
    func_names = {fn.__name__ for fn in WorkerSettings.functions}
    assert "cleanup_headscale_environment" in func_names
    assert "expire_connection_job" in func_names

    cron_names = {job.coroutine.__name__ for job in WorkerSettings.cron_jobs}
    assert cron_names == {
        "cleanup_expired_connections_cron",
        "garbage_collect_headscale_cron",
    }
    assert "sync_headscale_state_cron" not in cron_names


def test_api_cleanup_loop_delegated_to_worker_when_arq_and_redis_enabled():
    from app.main import _should_run_api_cleanup_loop

    assert _should_run_api_cleanup_loop(
        SimpleNamespace(arq_worker_enabled=True, redis_url="redis://redis:6379/0")
    ) is False
    assert _should_run_api_cleanup_loop(
        SimpleNamespace(arq_worker_enabled=False, redis_url="redis://redis:6379/0")
    ) is True
    assert _should_run_api_cleanup_loop(
        SimpleNamespace(arq_worker_enabled=True, redis_url="")
    ) is True


# ------------------------------------------------------------------------------
# 2. Task: cleanup_headscale_environment (sucesso, idempotência, retry backoff)
# ------------------------------------------------------------------------------


def test_cleanup_headscale_environment_success(sqlite_session_factory):
    with (
        patch("app.worker.tasks.SessionLocal", sqlite_session_factory),
        patch("app.worker.tasks.HeadscaleUserService") as mock_user_svc,
    ):
        result = asyncio.run(
            cleanup_headscale_environment({"job_try": 1}, "env-1", "env_env-1")
        )

    assert result == {"status": "deleted", "user": "env_env-1"}
    mock_user_svc.return_value.delete_user.assert_called_once_with("env_env-1")


def test_cleanup_headscale_environment_idempotent_on_404(sqlite_session_factory):
    with (
        patch("app.worker.tasks.SessionLocal", sqlite_session_factory),
        patch("app.worker.tasks.HeadscaleUserService") as mock_user_svc,
    ):
        mock_user_svc.return_value.delete_user.side_effect = HeadscaleNotFoundError(
            "not found", status_code=404
        )
        result = asyncio.run(
            cleanup_headscale_environment({"job_try": 1}, "env-1", "env_env-1")
        )

    assert result == {"status": "already_removed", "user": "env_env-1"}


def test_cleanup_headscale_environment_retries_with_exponential_backoff(sqlite_session_factory):
    with (
        patch("app.worker.tasks.SessionLocal", sqlite_session_factory),
        patch("app.worker.tasks.HeadscaleUserService") as mock_user_svc,
    ):
        mock_user_svc.return_value.delete_user.side_effect = RuntimeError("headscale timeout")
        with pytest.raises(Retry) as exc_info:
            asyncio.run(cleanup_headscale_environment({"job_try": 3}, "env-1", "env_env-1"))

    # attempt 3 -> 10 * 2^(3-1) = 40s
    assert exc_info.value.defer_score == 40_000


# ------------------------------------------------------------------------------
# 3. Task: expire_connection_job (delayed job de expiração exata)
# ------------------------------------------------------------------------------


def test_expire_connection_job_marks_pending_expired_and_deletes_node(sqlite_session_factory):
    db = sqlite_session_factory()
    user = User(name="Admin", email="admin@test.com", password_hash="hash")
    db.add(user)
    db.flush()

    env = Environment(user_id=user.id, name="prod", environment_token_hash="h1")
    db.add(env)
    db.flush()

    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="1", name="env_prod")
    db.add(hs_user)
    db.flush()

    container = PublishedContainer(
        environment_id=env.id,
        api_local_container_id="c-1",
        name="app-1",
        status="running",
    )
    db.add(container)
    db.flush()

    hs_node = HeadscaleNode(
        headscale_user_id=hs_user.id,
        published_container_id=container.id,
        headscale_node_id="42",
        hostname="client-app-1",
    )
    db.add(hs_node)
    db.flush()

    hs_key = HeadscalePreAuthKey(
        headscale_user_id=hs_user.id,
        published_container_id=container.id,
        headscale_key_id="k-1",
        key_name="hskey-1",
    )
    db.add(hs_key)
    db.flush()

    access_token = AccessToken(
        published_container_id=container.id,
        api_local_token_id="tok-1",
        token_hash="tokhash-1",
    )
    db.add(access_token)
    db.flush()

    expired_conn = Connection(
        published_container_id=container.id,
        access_token_id=access_token.id,
        headscale_preauth_key_id=hs_key.id,
        headscale_node_id=hs_node.id,
        status=ConnectionStatus.PENDING,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5),
    )
    connected_conn = Connection(
        published_container_id=container.id,
        access_token_id=access_token.id,
        headscale_preauth_key_id=hs_key.id,
        status=ConnectionStatus.CONNECTED,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5),
    )
    db.add_all([expired_conn, connected_conn])
    db.commit()
    expired_id = expired_conn.id
    connected_id = connected_conn.id
    db.close()

    with (
        patch("app.worker.tasks.SessionLocal", sqlite_session_factory),
        patch("app.worker.tasks.HeadscaleNodeService") as mock_node_svc,
    ):
        res_expired = asyncio.run(expire_connection_job({"job_try": 1}, expired_id))
        res_connected = asyncio.run(expire_connection_job({"job_try": 1}, connected_id))
        res_missing = asyncio.run(expire_connection_job({"job_try": 1}, 999999))

    assert res_expired["status"] == "expired"
    assert res_connected["status"] == "skipped"
    assert res_missing["status"] == "not_found"
    mock_node_svc.return_value.delete.assert_called_once_with("42")

    verify_db = sqlite_session_factory()
    assert verify_db.get(Connection, expired_id).status == ConnectionStatus.EXPIRED
    assert verify_db.get(Connection, connected_id).status == ConnectionStatus.CONNECTED
    verify_db.close()


# ------------------------------------------------------------------------------
# 4. Integração nos Serviços da API (EnvironmentService & ClientConnectionService)
# ------------------------------------------------------------------------------


def test_environment_delete_enqueues_async_cleanup_when_queue_active(sqlite_session_factory):
    db = sqlite_session_factory()
    user = User(name="Owner", email="owner@test.com", password_hash="hash")
    db.add(user)
    db.flush()

    env = Environment(user_id=user.id, name="homolog", environment_token_hash="h2")
    db.add(env)
    db.flush()

    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="9", name="env_homolog")
    db.add(hs_user)
    db.commit()

    enqueued_calls = []

    def fake_enqueue(func_name, *args, **kwargs):
        enqueued_calls.append((func_name, args, kwargs))
        return True

    set_enqueue_override(fake_enqueue)

    with patch("app.services.headscale.provisioning_service.HeadscaleProvisioningService") as mock_prov:
        EnvironmentService(db).delete(user, env.id)

    assert len(enqueued_calls) == 1
    assert enqueued_calls[0][0] == "cleanup_headscale_environment"
    assert enqueued_calls[0][1] == (env.id, "env_homolog")
    assert enqueued_calls[0][2]["job_id"] == f"cleanup-env:{env.id}"
    mock_prov.assert_not_called()
    assert db.get(Environment, env.id) is None
    db.close()


def test_client_connection_service_schedules_delayed_expiration_job():
    db = MagicMock()
    service = ClientConnectionService(db)

    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    fake_conn = SimpleNamespace(id="conn-999", expires_at=expires_at)
    fake_key = SimpleNamespace(key="hskey-123")
    fake_context = SimpleNamespace()
    fake_result = SimpleNamespace(allowed=True)

    service.resolver.resolve = MagicMock(return_value=fake_context)
    service.authorization_service.authorize = MagicMock(return_value=fake_result)
    service.provision_service.provision = MagicMock(return_value=(fake_conn, fake_key))
    service.audit_service.record_attempt = MagicMock()
    service.response_builder.build = MagicMock(return_value="ok-dto")

    enqueued = []

    def fake_enqueue(func_name, *args, **kwargs):
        enqueued.append((func_name, args, kwargs))
        return True

    set_enqueue_override(fake_enqueue)

    req = SimpleNamespace(access_token="raw-tok")
    resp = service.connect(req, client_ip="127.0.0.1")

    assert resp == "ok-dto"
    assert len(enqueued) == 1
    assert enqueued[0][0] == "expire_connection_job"
    assert enqueued[0][1] == ("conn-999",)
    assert enqueued[0][2]["defer_until"] == expires_at
    assert enqueued[0][2]["job_id"] == "expire-conn:conn-999"
