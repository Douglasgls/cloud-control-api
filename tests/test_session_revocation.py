import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.dtos.environment_sync import PublishedAccessTokenSnapshotDTO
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
from app.services.access_token_sync_service import AccessTokenSyncService
from app.services.client_connection_service import ClientConnectionService
from app.services.session_revocation_service import SessionRevocationService
from app.worker.queue import reset_enqueue_override, set_enqueue_override
from app.worker.tasks import revoke_token_sessions_job


@pytest.fixture
def session_factory():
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
def cleanup_override():
    yield
    reset_enqueue_override()


def _seed_connected_session(db, *, token_hash: str = "hash_tok_1", expires_delta_hours: int = 2):
    user = User(name="Owner", email=f"{token_hash}@test.com", password_hash="h")
    db.add(user)
    db.flush()

    env = Environment(id=f"env-{token_hash}", name="Prod", user_id=user.id, environment_token_hash=f"eh-{token_hash}")
    db.add(env)
    db.flush()

    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="1", name=f"env_{env.id}")
    db.add(hs_user)
    db.flush()

    ct = PublishedContainer(
        id=f"ct-{token_hash}",
        environment_id=env.id,
        api_local_container_id=f"l-{token_hash}",
        name="filegator",
        status="running",
    )
    db.add(ct)
    db.flush()

    hs_key = HeadscalePreAuthKey(
        headscale_user_id=hs_user.id,
        published_container_id=ct.id,
        headscale_key_id=f"k-{token_hash}",
        key_name=f"key-{token_hash}",
        used=True,
    )
    db.add(hs_key)
    db.flush()

    hs_node = HeadscaleNode(
        headscale_user_id=hs_user.id,
        published_container_id=None,
        headscale_node_id="77",
        hostname="client-filegator",
        online=True,
    )
    db.add(hs_node)
    db.flush()

    token = AccessToken(
        published_container_id=ct.id,
        api_local_token_id=f"api-tok-{token_hash}",
        token_hash=token_hash,
        active=True,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=expires_delta_hours),
    )
    db.add(token)
    db.flush()

    conn = Connection(
        published_container_id=ct.id,
        access_token_id=token.id,
        headscale_preauth_key_id=hs_key.id,
        headscale_node_id=hs_node.id,
        status=ConnectionStatus.CONNECTED,
        connected_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(conn)
    db.commit()
    return ct, token, conn, hs_node


def test_session_revocation_deletes_headscale_node_and_marks_connection_revoked(session_factory):
    db = session_factory()
    _, token, conn, hs_node = _seed_connected_session(db, token_hash="tok_revoke_1")

    mock_node_svc = MagicMock()
    service = SessionRevocationService(db, node_service=mock_node_svc)
    res = service.revoke_sessions_for_access_token(token.id, reason="token_revoked")

    assert res["connections_revoked"] == 1
    assert res["headscale_nodes_deleted"] == 1
    mock_node_svc.delete.assert_called_once_with("77")

    refreshed_conn = db.get(Connection, conn.id)
    assert refreshed_conn.status == ConnectionStatus.REVOKED
    assert refreshed_conn.disconnected_at is not None
    assert refreshed_conn.headscale_node_id is None
    assert db.get(HeadscaleNode, hs_node.id) is None
    db.close()


def test_access_token_sync_revokes_active_session_on_revoke_and_on_deletion(session_factory):
    db = session_factory()
    ct, token, conn, _ = _seed_connected_session(db, token_hash="tok_sync_rev")

    # 1. Agente marca o token como revogado (active=False)
    revoked_dto = PublishedAccessTokenSnapshotDTO(
        id=token.api_local_token_id,
        token_hash=token.token_hash,
        active=False,
        revoked_at=datetime.now(timezone.utc).isoformat(),
    )
    with patch("app.services.session_revocation_service.HeadscaleNodeService") as mock_ns:
        AccessTokenSyncService(db).sync_tokens(ct.id, [revoked_dto])
        db.commit()

    mock_ns.return_value.delete.assert_called_once_with("77")
    assert db.get(Connection, conn.id).status == ConnectionStatus.REVOKED
    db.close()

    # 2. Agente remove completamente o token do snapshot (lista vazia)
    db2 = session_factory()
    ct2, token2, conn2, _ = _seed_connected_session(db2, token_hash="tok_sync_del")
    with patch("app.services.session_revocation_service.HeadscaleNodeService") as mock_ns2:
        AccessTokenSyncService(db2).sync_tokens(ct2.id, [])
        db2.commit()

    mock_ns2.return_value.delete.assert_called_once_with("77")
    assert db2.get(AccessToken, token2.id).active is False
    assert db2.get(Connection, conn2.id).status == ConnectionStatus.REVOKED
    db2.close()


def test_revoke_token_sessions_job_skips_valid_and_revokes_expired(session_factory):
    db = session_factory()
    _, valid_tok, valid_conn, _ = _seed_connected_session(db, token_hash="tok_still_ok", expires_delta_hours=5)
    valid_tok_id = valid_tok.id
    valid_conn_id = valid_conn.id

    _, exp_tok, exp_conn, _ = _seed_connected_session(db, token_hash="tok_expired_now", expires_delta_hours=-1)
    exp_tok_id = exp_tok.id
    exp_conn_id = exp_conn.id
    db.close()

    with (
        patch("app.worker.tasks.SessionLocal", session_factory),
        patch("app.services.session_revocation_service.HeadscaleNodeService") as mock_ns,
    ):
        r_valid = asyncio.run(revoke_token_sessions_job({}, valid_tok_id))
        r_exp = asyncio.run(revoke_token_sessions_job({}, exp_tok_id))

    assert r_valid["status"] == "still_valid"
    assert r_exp["connections_revoked"] == 1
    mock_ns.return_value.delete.assert_called_once_with("77")

    verify_db = session_factory()
    assert verify_db.get(Connection, valid_conn_id).status == ConnectionStatus.CONNECTED
    assert verify_db.get(Connection, exp_conn_id).status == ConnectionStatus.REVOKED
    verify_db.close()


def test_client_connection_connect_schedules_delayed_token_revocation():
    db = MagicMock()
    service = ClientConnectionService(db)

    conn_exp = datetime.now(timezone.utc) + timedelta(minutes=5)
    tok_exp = datetime.now(timezone.utc) + timedelta(hours=2)
    fake_conn = SimpleNamespace(id=101, expires_at=conn_exp)
    fake_tok = SimpleNamespace(id=55, expires_at=tok_exp)
    fake_key = SimpleNamespace(key="hskey-abc")
    fake_context = SimpleNamespace(access_token=fake_tok)
    fake_result = SimpleNamespace(allowed=True)

    service.resolver.resolve = MagicMock(return_value=fake_context)
    service.authorization_service.authorize = MagicMock(return_value=fake_result)
    service.provision_service.provision = MagicMock(return_value=(fake_conn, fake_key))
    service.audit_service.record_attempt = MagicMock()
    service.response_builder.build = MagicMock(return_value="ok-dto")

    enqueued = []
    set_enqueue_override(lambda fn, *args, **kwargs: (enqueued.append((fn, args, kwargs)) or True))

    service.connect(SimpleNamespace(access_token="raw"), client_ip="127.0.0.1")

    job_names = [e[0] for e in enqueued]
    assert "expire_connection_job" in job_names
    assert "revoke_token_sessions_job" in job_names
    rev_job = next(e for e in enqueued if e[0] == "revoke_token_sessions_job")
    assert rev_job[1] == (55, "token_expired")
    assert rev_job[2]["defer_until"] == tok_exp
    assert rev_job[2]["job_id"] == "revoke-token:55"
