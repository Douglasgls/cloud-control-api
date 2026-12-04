from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.integrations.headscale.exceptions import HeadscaleConnectionError
from app.models.base import Base
from app.models.environment import Environment
from app.models.headscale_node import HeadscaleNode
from app.models.headscale_user import HeadscaleUser
from app.models.published_container import PublishedContainer
from app.models.user import User
from app.services.headscale.garbage_collector_service import HeadscaleGarbageCollectorService


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


def _api_node(
    node_id: str,
    user_name: str,
    *,
    online: bool = False,
    last_seen: datetime | None = None,
    expiry: datetime | None = None,
    machine_key: str | None = None,
    node_key: str | None = None,
    ips: list[str] | None = None,
):
    return SimpleNamespace(
        id=node_id,
        name=f"node-{node_id}",
        givenName=f"node-{node_id}",
        user=SimpleNamespace(name=user_name),
        online=online,
        lastSeen=last_seen.isoformat() if last_seen else None,
        expiry=expiry.isoformat() if expiry else None,
        machineKey=machine_key,
        nodeKey=node_key,
        ipAddresses=ips or [],
    )


def test_gc_purges_deleted_environment_users_and_nodes_preserving_active_and_default(db_session):
    user = User(name="Admin", email="admin@gc.test", password_hash="h")
    db_session.add(user)
    db_session.flush()

    active_env = Environment(id="active-env", name="Prod", user_id=user.id, environment_token_hash="th")
    db_session.add(active_env)
    db_session.flush()

    hs_active_user = HeadscaleUser(environment_id=active_env.id, headscale_user_id="1", name="env_active-env")
    db_session.add(hs_active_user)
    db_session.commit()

    now = datetime.now(timezone.utc)
    fake_client = MagicMock()
    fake_client.list_users.return_value = SimpleNamespace(
        users=[
            SimpleNamespace(name="default"),
            SimpleNamespace(name="env_active-env"),
            SimpleNamespace(name="env_deleted-env"),
        ]
    )
    fake_client.list_nodes.return_value = SimpleNamespace(
        nodes=[
            _api_node("10", "default", online=False, last_seen=now - timedelta(days=3)),
            _api_node("11", "env_active-env", online=True, last_seen=now),
            _api_node("12", "env_deleted-env", online=False, last_seen=now - timedelta(hours=2)),
            _api_node("13", "env_deleted-env", online=True, last_seen=now),
        ]
    )

    summary = HeadscaleGarbageCollectorService(db_session, client=fake_client, grace_minutes=10).collect()

    assert summary["error"] is False
    assert summary["orphan_users_deleted"] == 1
    assert summary["orphan_env_nodes_deleted"] == 2
    fake_client.delete_node.assert_any_call("12")
    fake_client.delete_node.assert_any_call("13")
    fake_client.delete_user.assert_called_once_with("env_deleted-env")


def test_gc_purges_orphan_offline_container_nodes_and_stale_db_records_with_grace_protection(db_session):
    user = User(name="Admin", email="admin2@gc.test", password_hash="h")
    db_session.add(user)
    db_session.flush()

    env = Environment(id="env-1", name="Prod", user_id=user.id, environment_token_hash="th2")
    db_session.add(env)
    db_session.flush()

    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="1", name="env_env-1")
    db_session.add(hs_user)
    db_session.flush()

    active_ct = PublishedContainer(
        id="ct-active",
        environment_id=env.id,
        api_local_container_id="local-1",
        name="arquivos",
        status="running",
    )
    db_session.add(active_ct)
    db_session.flush()

    # Nó 20: vinculado a container ativo (mesmo offline, NÃO deve ser apagado)
    db_node_linked = HeadscaleNode(
        headscale_user_id=hs_user.id,
        published_container_id=active_ct.id,
        headscale_node_id="20",
        hostname="arquivos",
        online=False,
    )
    # Nó 21: órfão (sem container), offline há 30 min (DEVE ser apagado do Headscale e do DB)
    db_node_orphan_old = HeadscaleNode(
        headscale_user_id=hs_user.id,
        published_container_id=None,
        headscale_node_id="21",
        hostname="antigo",
        online=False,
    )
    # Nó 22: órfão, mas offline há apenas 2 min (dentro da carência de 10 min -> NÃO apagar)
    db_node_orphan_recent = HeadscaleNode(
        headscale_user_id=hs_user.id,
        published_container_id=None,
        headscale_node_id="22",
        hostname="recente",
        online=False,
    )
    # Nó 99: registro fantasma no DB que nem existe mais na API do Headscale (DEVE ser apagado do DB)
    db_node_ghost = HeadscaleNode(
        headscale_user_id=hs_user.id,
        published_container_id=None,
        headscale_node_id="99",
        hostname="fantasma",
        online=False,
    )
    db_session.add_all([db_node_linked, db_node_orphan_old, db_node_orphan_recent, db_node_ghost])
    db_session.commit()

    now = datetime.now(timezone.utc)
    fake_client = MagicMock()
    fake_client.list_users.return_value = SimpleNamespace(users=[SimpleNamespace(name="env_env-1")])
    fake_client.list_nodes.return_value = SimpleNamespace(
        nodes=[
            _api_node("20", "env_env-1", online=False, last_seen=now - timedelta(hours=5)),
            _api_node("21", "env_env-1", online=False, last_seen=now - timedelta(minutes=30)),
            _api_node("22", "env_env-1", online=False, last_seen=now - timedelta(minutes=2)),
        ]
    )

    summary = HeadscaleGarbageCollectorService(db_session, client=fake_client, grace_minutes=10).collect()

    assert summary["error"] is False
    assert summary["orphan_headscale_nodes_deleted"] == 1
    assert summary["stale_db_nodes_deleted"] == 1
    fake_client.delete_node.assert_called_once_with("21")

    remaining_ids = {n.headscale_node_id for n in db_session.query(HeadscaleNode).all()}
    assert remaining_ids == {"20", "22"}


def test_gc_fails_safe_when_headscale_is_unavailable(db_session):
    user = User(name="Admin", email="admin3@gc.test", password_hash="h")
    db_session.add(user)
    db_session.flush()
    env = Environment(id="env-down", name="Prod", user_id=user.id, environment_token_hash="th3")
    db_session.add(env)
    db_session.flush()
    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="1", name="env_env-down")
    db_session.add(hs_user)
    db_session.flush()
    db_node = HeadscaleNode(
        headscale_user_id=hs_user.id,
        published_container_id=None,
        headscale_node_id="50",
        hostname="keep-me",
        online=False,
    )
    db_session.add(db_node)
    db_session.commit()

    fake_client = MagicMock()
    fake_client.list_users.side_effect = HeadscaleConnectionError("unreachable")

    summary = HeadscaleGarbageCollectorService(db_session, client=fake_client).collect()

    assert summary["error"] is True
    assert db_session.query(HeadscaleNode).count() == 1
