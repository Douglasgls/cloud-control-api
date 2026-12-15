import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.dtos.client_connection import ClientConnectionConfirmRequestDTO, ValidationCode
from app.models.access_token import AccessToken
from app.models.base import Base
from app.models.connection import Connection
from app.models.connection_status import ConnectionStatus
from app.services.client_connection_confirm_service import ClientConnectionConfirmService


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def _create_token(db_session, raw_token: str, *, token_id: int = 1, active: bool = True, revoked_at=None) -> AccessToken:
    token = AccessToken(
        id=token_id,
        published_container_id="cont-1",
        api_local_token_id=f"local-tok-{token_id}",
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        active=active,
        revoked_at=revoked_at,
    )
    db_session.add(token)
    db_session.flush()
    return token


def test_confirm_valid_uuid_with_owner_token(db_session):
    raw_token = "raw-valid-token-1"
    token = _create_token(db_session, raw_token, token_id=1)

    conn_public_id = str(uuid4())
    conn = Connection(
        id=10,
        public_id=conn_public_id,
        published_container_id="cont-1",
        access_token_id=token.id,
        headscale_preauth_key_id="k1",
        status=ConnectionStatus.PENDING,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db_session.add(conn)
    db_session.commit()

    service = ClientConnectionConfirmService(db_session)
    req = ClientConnectionConfirmRequestDTO(connection_id=conn_public_id, access_token=raw_token)
    res = service.confirm(req)

    assert res.success is True
    assert res.connection_id == conn_public_id
    assert res.status == ConnectionStatus.CONNECTED

    db_session.refresh(conn)
    assert conn.status == ConnectionStatus.CONNECTED
    assert conn.connected_at is not None


def test_confirm_rejects_mismatched_access_token(db_session):
    owner_token = _create_token(db_session, "raw-owner-token", token_id=1)
    _create_token(db_session, "raw-attacker-token", token_id=2)

    conn_public_id = str(uuid4())
    conn = Connection(
        id=11,
        public_id=conn_public_id,
        published_container_id="cont-1",
        access_token_id=owner_token.id,
        headscale_preauth_key_id="k1",
        status=ConnectionStatus.PENDING,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db_session.add(conn)
    db_session.commit()

    service = ClientConnectionConfirmService(db_session)
    req = ClientConnectionConfirmRequestDTO(connection_id=conn_public_id, access_token="raw-attacker-token")
    res = service.confirm(req)

    assert res.success is False
    assert res.code == ValidationCode.TOKEN_NOT_FOUND
    db_session.refresh(conn)
    assert conn.status == ConnectionStatus.PENDING


def test_confirm_rejects_revoked_access_token(db_session):
    raw_token = "raw-revoked-token"
    token = _create_token(
        db_session,
        raw_token,
        token_id=3,
        active=False,
        revoked_at=datetime.now(timezone.utc),
    )

    conn_public_id = str(uuid4())
    conn = Connection(
        id=12,
        public_id=conn_public_id,
        published_container_id="cont-1",
        access_token_id=token.id,
        headscale_preauth_key_id="k1",
        status=ConnectionStatus.PENDING,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db_session.add(conn)
    db_session.commit()

    service = ClientConnectionConfirmService(db_session)
    req = ClientConnectionConfirmRequestDTO(connection_id=conn_public_id, access_token=raw_token)
    res = service.confirm(req)

    assert res.success is False
    assert res.code == ValidationCode.TOKEN_REVOKED
    db_session.refresh(conn)
    assert conn.status == ConnectionStatus.PENDING


def test_confirm_invalid_uuid_returns_404(db_session):
    raw_token = "raw-valid-token-404"
    _create_token(db_session, raw_token, token_id=4)
    db_session.commit()

    service = ClientConnectionConfirmService(db_session)
    req = ClientConnectionConfirmRequestDTO(connection_id=str(uuid4()), access_token=raw_token)
    res = service.confirm(req)

    assert res.success is False
    assert res.code == ValidationCode.CONNECTION_NOT_FOUND


def test_confirm_enumeration_prevention(db_session):
    raw_token = "raw-valid-token-enum"
    token = _create_token(db_session, raw_token, token_id=5)

    conn_public_id = str(uuid4())
    conn = Connection(
        id=42,
        public_id=conn_public_id,
        published_container_id="cont-1",
        access_token_id=token.id,
        headscale_preauth_key_id="k1",
        status=ConnectionStatus.PENDING,
    )
    db_session.add(conn)
    db_session.commit()

    service = ClientConnectionConfirmService(db_session)
    # Attempting to guess integer "42" as string fails because public_id is UUID
    req = ClientConnectionConfirmRequestDTO(connection_id="42", access_token=raw_token)
    res = service.confirm(req)

    assert res.success is False
    assert res.code == ValidationCode.CONNECTION_NOT_FOUND


def test_confirm_revoked_or_expired_connection(db_session):
    raw_token = "raw-valid-token-revconn"
    token = _create_token(db_session, raw_token, token_id=6)

    conn_revoked = Connection(
        id=1,
        public_id=str(uuid4()),
        published_container_id="cont-1",
        access_token_id=token.id,
        headscale_preauth_key_id="k1",
        status=ConnectionStatus.REVOKED,
    )
    db_session.add(conn_revoked)
    db_session.commit()

    service = ClientConnectionConfirmService(db_session)
    req = ClientConnectionConfirmRequestDTO(connection_id=conn_revoked.public_id, access_token=raw_token)
    res = service.confirm(req)

    assert res.success is False
    assert res.code == ValidationCode.CONNECTION_EXPIRED
