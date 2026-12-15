import hashlib
from datetime import datetime, timedelta, timezone
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import get_db
from app.dtos.client_connection import (
    AuthorizedConnectionContext,
    ClientConnectionRequestDTO,
    ValidationCode,
)
from app.main import app
from app.models.access_token import AccessToken
from app.models.base import Base
from app.models.environment import Environment
from app.models.published_container import PublishedContainer
from app.models.published_node import PublishedNode
from app.models.user import User
from app.services.access_token_resolver import AccessTokenResolver
from app.services.client_connection_resolver import ClientConnectionResolver
from app.services.client_connection_service import ClientConnectionService
from app.services.container_access_authorization_service import (
    ContainerAccessAuthorizationService,
)

from sqlalchemy.pool import StaticPool

# Set up in-memory SQLite database for testing
SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(scope="function")
def db_session():
    Base.metadata.create_all(bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture(scope="function")
def client(db_session):
    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def create_full_valid_setup(db) -> tuple[str, AccessToken, PublishedContainer, Environment, PublishedNode]:
    import uuid
    raw_token = f"valid_secret_token_{uuid.uuid4().hex}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    user = User(name="Test User", email=f"test_{uuid.uuid4().hex}@example.com", password_hash="hash")
    db.add(user)
    db.flush()

    env = Environment(
        id="env-uuid-1234",
        user_id=user.id,
        name="Test Env",
        description="Test",
        environment_token_hash="env_hash_1234",
        status_online=True,
    )
    db.add(env)
    db.flush()

    container = PublishedContainer(
        environment_id=env.id,
        api_local_container_id="100",
        container_number=100,
        name="my-container",
        status="running",
    )
    db.add(container)
    db.flush()

    node = PublishedNode(
        published_container_id=container.id,
        installed=True,
        service_running=True,
        version="1.50.0",
        machine_id="machine-123",
        node_key="node-key-456",
        tailscale_ip="100.64.0.1\nfd7a:115c:a1e0::2",
        online=True,
    )
    db.add(node)
    db.flush()

    access_token = AccessToken(
        published_container_id=container.id,
        api_local_token_id="tok-1",
        token_hash=token_hash,
        expires_at=None,
        active=True,
    )
    db.add(access_token)
    db.commit()

    return raw_token, access_token, container, env, node


# --- UNIT TESTS: AccessTokenResolver & ClientConnectionResolver ---

def test_access_token_resolver(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    resolver = AccessTokenResolver(db_session)

    token_hash, resolved = resolver.resolve(raw_token)
    assert resolved is not None
    assert resolved.id == access_token.id

    _, not_found = resolver.resolve("non_existent_token")
    assert not_found is None


def test_client_connection_resolver(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    resolver = ClientConnectionResolver(db_session)

    context = resolver.resolve(raw_token)
    assert context.access_token.id == access_token.id
    assert context.published_container.id == container.id
    assert context.environment.id == env.id
    assert context.published_node.id == node.id


# --- UNIT TESTS: ContainerAccessAuthorizationService (All 11 validations) ---

def test_validation_1_token_not_found():
    service = ContainerAccessAuthorizationService()
    ctx = AuthorizedConnectionContext(raw_token="raw", token_hash="hash", access_token=None)
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.TOKEN_NOT_FOUND


def test_validation_2_token_revoked(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    access_token.active = False
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.TOKEN_REVOKED


def test_validation_3_token_expired(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    access_token.expires_at = datetime.now() - timedelta(days=1)
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.TOKEN_EXPIRED


def test_validation_3_token_short_lived_valid_naive_utc(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    # 10 minutes in the future, naive UTC as stored by SQLite/Postgres TIMESTAMP WITHOUT TIME ZONE
    access_token.expires_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).replace(tzinfo=None)
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is True


def test_validation_3_token_short_lived_valid_aware_utc(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    # 1 hour in the future with explicit UTC timezone
    access_token.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is True


def test_validation_3_token_expired_recent_utc(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    # Expired 1 minute ago in UTC
    access_token.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.TOKEN_EXPIRED


def test_validation_4_environment_not_found():
    service = ContainerAccessAuthorizationService()
    token = AccessToken(published_container_id="1", token_hash="h", active=True)
    ctx = AuthorizedConnectionContext(raw_token="r", token_hash="h", access_token=token, environment=None)
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.ENVIRONMENT_NOT_FOUND


def test_validation_5_environment_offline(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    env.status_online = False
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.ENVIRONMENT_OFFLINE


def test_validation_6_container_not_found():
    service = ContainerAccessAuthorizationService()
    token = AccessToken(published_container_id="1", token_hash="h", active=True)
    env = Environment(id="env", user_id=1, name="e", environment_token_hash="h", status_online=True)
    ctx = AuthorizedConnectionContext(raw_token="r", token_hash="h", access_token=token, environment=env, published_container=None)
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.CONTAINER_NOT_FOUND


def test_validation_7_container_offline(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    container.status = "stopped"
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.CONTAINER_OFFLINE


def test_validation_8_node_not_found(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    db_session.delete(node)
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.NODE_NOT_FOUND


def test_validation_9_tailscale_not_installed(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    node.installed = False
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.TAILSCALE_NOT_INSTALLED


def test_validation_10_tailscale_service_stopped(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    node.service_running = False
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.TAILSCALE_SERVICE_STOPPED


def test_validation_11_node_offline(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    node.online = False
    db_session.commit()

    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)
    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is False
    assert result.code == ValidationCode.NODE_OFFLINE


def test_validation_all_pass_success(db_session):
    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    resolver = ClientConnectionResolver(db_session)
    ctx = resolver.resolve(raw_token)

    service = ContainerAccessAuthorizationService()
    result = service.authorize(ctx)
    assert result.allowed is True
    assert result.code is None
    assert result.context == ctx


# --- INTEGRATION TESTS: ClientConnectionService & POST /client/connect API ---

def test_api_connect_success(client, db_session):
    from unittest.mock import patch
    from app.models.headscale_user import HeadscaleUser
    from app.models.headscale_preauth_key import HeadscalePreAuthKey
    from app.models.connection import Connection

    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)

    hs_user = HeadscaleUser(id="hu-1", environment_id=env.id, headscale_user_id="hs-u1", name=f"env_{env.id}")
    db_session.add(hs_user)
    db_session.flush()

    mock_key = HeadscalePreAuthKey(
        id="key-uuid-1",
        headscale_user_id=hs_user.id,
        published_container_id=container.id,
        headscale_key_id="hk-1",
        key_name="hs_pk_client_secret_999",
        reusable=False,
        ephemeral=False,
        used=False,
        expiration=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db_session.add(mock_key)
    db_session.commit()

    with patch(
        "app.services.connection_provision_service.HeadscaleProvisioningService.create_preauth_key",
        return_value=mock_key,
    ):
        res = client.post("/api/client/connect", json={"access_token": raw_token})

    assert res.status_code == 200
    data = res.json()
    assert data["authorized"] is True
    assert data["code"] is None
    assert data["connection"]["connection_id"] is not None
    assert data["connection"]["login_server"] is not None
    assert data["connection"]["preauth_key"] == "hs_pk_client_secret_999"
    assert data["connection"]["hostname"] == "my-container"
    assert data["connection"]["tailscale_ip"] == "100.64.0.1"
    assert data["connection"]["tailscale_ipv6"] == "fd7a:115c:a1e0::2"
    assert data["connection"]["expires_at"] is not None

    conn = db_session.query(Connection).filter(Connection.access_token_id == access_token.id).first()
    assert conn is not None
    assert conn.status == "PENDING"
    assert conn.headscale_preauth_key_id == mock_key.id
    assert data["connection"]["connection_id"] == conn.public_id



def test_api_connect_token_not_found(client, db_session):
    res = client.post("/api/client/connect", json={"access_token": "invalid_token_999"})
    assert res.status_code == 401
    data = res.json()
    assert data["authorized"] is False
    assert data["code"] == "TOKEN_NOT_FOUND"


def test_api_connect_container_offline(client, db_session):
    raw_token, _, container, _, _ = create_full_valid_setup(db_session)
    container.status = "stopped"
    db_session.commit()

    res = client.post("/api/client/connect", json={"access_token": raw_token})
    assert res.status_code == 403
    data = res.json()
    assert data["authorized"] is False
    assert data["code"] == "CONTAINER_OFFLINE"


def test_api_confirm_success(client, db_session):
    from unittest.mock import patch
    from app.models.headscale_user import HeadscaleUser
    from app.models.headscale_preauth_key import HeadscalePreAuthKey
    from app.models.connection import Connection

    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    hs_user = HeadscaleUser(id="hu-2", environment_id=env.id, headscale_user_id="hs-u2", name=f"env_{env.id}")
    db_session.add(hs_user)
    db_session.flush()

    mock_key = HeadscalePreAuthKey(
        id="key-uuid-2",
        headscale_user_id=hs_user.id,
        published_container_id=container.id,
        headscale_key_id="hk-2",
        key_name="hs_pk_client_secret_888",
        reusable=False,
        ephemeral=False,
        used=False,
        expiration=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db_session.add(mock_key)
    db_session.commit()

    with patch(
        "app.services.connection_provision_service.HeadscaleProvisioningService.create_preauth_key",
        return_value=mock_key,
    ):
        res_connect = client.post("/api/client/connect", json={"access_token": raw_token})
    
    conn_id = res_connect.json()["connection"]["connection_id"]

    res_confirm = client.post(
        "/api/client/confirm",
        json={"connection_id": conn_id, "access_token": raw_token},
    )
    assert res_confirm.status_code == 200
    confirm_data = res_confirm.json()
    assert confirm_data["success"] is True
    assert confirm_data["connection_id"] == conn_id
    assert confirm_data["status"] == "CONNECTED"
    assert confirm_data["connected_at"] is not None

    conn = db_session.query(Connection).filter(Connection.public_id == conn_id).first()
    assert conn.status == "CONNECTED"
    assert conn.connected_at is not None

    # Test idempotency: second confirm returns 200 OK without error
    res_confirm_2 = client.post(
        "/api/client/confirm",
        json={"connection_id": conn_id, "access_token": raw_token},
    )
    assert res_confirm_2.status_code == 200
    assert res_confirm_2.json()["success"] is True
    assert res_confirm_2.json()["status"] == "CONNECTED"


def test_api_confirm_not_found(client, db_session):
    raw_token, _, _, _, _ = create_full_valid_setup(db_session)
    res = client.post(
        "/api/client/confirm",
        json={"connection_id": "00000000-0000-0000-0000-000000000000", "access_token": raw_token},
    )
    assert res.status_code == 404
    data = res.json()
    assert data["success"] is False
    assert data["code"] == "CONNECTION_NOT_FOUND"


def test_api_confirm_rejects_missing_or_invalid_access_token(client, db_session):
    res_missing = client.post(
        "/api/client/confirm",
        json={"connection_id": "00000000-0000-0000-0000-000000000000"},
    )
    assert res_missing.status_code == 422

    res_invalid = client.post(
        "/api/client/confirm",
        json={"connection_id": "00000000-0000-0000-0000-000000000000", "access_token": "invalid-tok"},
    )
    assert res_invalid.status_code == 401
    assert res_invalid.json()["code"] == "TOKEN_NOT_FOUND"


def test_api_confirm_expired(client, db_session):
    from app.models.connection import Connection
    from app.models.headscale_user import HeadscaleUser
    from app.models.headscale_preauth_key import HeadscalePreAuthKey
    from app.models.connection_status import ConnectionStatus

    raw_token, access_token, container, env, node = create_full_valid_setup(db_session)
    hs_user = HeadscaleUser(id="hu-3", environment_id=env.id, headscale_user_id="hs-u3", name=f"env_{env.id}")
    db_session.add(hs_user)
    db_session.flush()

    mock_key = HeadscalePreAuthKey(
        id="key-uuid-3",
        headscale_user_id=hs_user.id,
        published_container_id=container.id,
        headscale_key_id="hk-3",
        key_name="hs_pk_expired_777",
        reusable=False,
        ephemeral=False,
        used=False,
        expiration=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    db_session.add(mock_key)
    db_session.flush()

    conn = Connection(
        published_container_id=container.id,
        access_token_id=access_token.id,
        headscale_preauth_key_id=mock_key.id,
        status=ConnectionStatus.PENDING,
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    db_session.add(conn)
    db_session.commit()

    res = client.post("/api/client/confirm", json={"connection_id": conn.public_id, "access_token": raw_token})

    assert res.status_code == 400
    data = res.json()
    assert data["success"] is False
    assert data["code"] == "CONNECTION_EXPIRED"

    # Verify status in DB was NOT mutated to EXPIRED by request validation
    db_session.refresh(conn)
    assert conn.status == ConnectionStatus.PENDING


def test_parse_tailscale_ips():
    from app.services.connection_response_builder import parse_tailscale_ips

    v4, v6 = parse_tailscale_ips("100.64.0.2\nfd7a:115c:a1e0::2")
    assert v4 == "100.64.0.2"
    assert v6 == "fd7a:115c:a1e0::2"

    v4, v6 = parse_tailscale_ips("100.64.0.5")
    assert v4 == "100.64.0.5"
    assert v6 is None

    v4, v6 = parse_tailscale_ips("fd7a:115c:a1e0::9")
    assert v4 is None
    assert v6 == "fd7a:115c:a1e0::9"

    v4, v6 = parse_tailscale_ips(None)
    assert v4 is None
    assert v6 is None



