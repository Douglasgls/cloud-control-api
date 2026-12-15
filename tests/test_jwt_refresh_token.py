import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.jwt import decode_access_token, decode_refresh_token
from app.auth.password import hash_password
from app.core.redis import reset_redis_client_override, set_redis_client_override
from app.db.database import get_db
from app.main import app
from app.models.base import Base
from app.models.user import User


class _FakeRedis:
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def setex(self, key: str, time: int, value: str) -> bool:
        self._store[key] = str(value)
        return True

    def exists(self, key: str) -> int:
        return 1 if key in self._store else 0

    def incr(self, key: str) -> int:
        val = int(self._store.get(key, "0")) + 1
        self._store[key] = str(val)
        return val

    def expire(self, key: str, time: int) -> bool:
        return True

    def ttl(self, key: str) -> int:
        return 60


@pytest.fixture
def auth_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    db = TestingSessionLocal()
    user = User(
        name="Douglas",
        email="douglas@example.com",
        password_hash=hash_password("SenhaForte123!"),
    )
    db.add(user)
    db.commit()
    db.close()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    fake_redis = _FakeRedis()
    set_redis_client_override(fake_redis)
    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app) as client:
        yield client

    app.dependency_overrides.clear()
    reset_redis_client_override()
    Base.metadata.drop_all(bind=engine)


def test_login_returns_access_and_refresh_tokens_with_distinct_types(auth_client):
    resp = auth_client.post(
        "/api/auth/login",
        json={"email": "douglas@example.com", "password": "SenhaForte123!"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["access_token"]
    assert body["refresh_token"]
    assert body["expires_in"] > 0

    access_payload = decode_access_token(body["access_token"])
    refresh_payload = decode_refresh_token(body["refresh_token"])
    assert access_payload["type"] == "user"
    assert refresh_payload["type"] == "refresh"
    assert access_payload["jti"] != refresh_payload["jti"]


def test_refresh_token_cannot_access_protected_routes_and_access_cannot_refresh(auth_client):
    login_body = auth_client.post(
        "/api/auth/login",
        json={"email": "douglas@example.com", "password": "SenhaForte123!"},
    ).json()

    # Refresh token rejeitado em rota protegida de usuário
    env_resp = auth_client.get(
        "/api/environments",
        headers={"Authorization": f"Bearer {login_body['refresh_token']}"},
    )
    assert env_resp.status_code == 401

    # Access token rejeitado no endpoint /auth/refresh
    ref_resp = auth_client.post(
        "/api/auth/refresh",
        json={"refresh_token": login_body["access_token"]},
    )
    assert ref_resp.status_code == 401


def test_refresh_rotates_tokens_and_invalidates_previous_refresh_token(auth_client):
    login_body = auth_client.post(
        "/api/auth/login",
        json={"email": "douglas@example.com", "password": "SenhaForte123!"},
    ).json()

    old_refresh = login_body["refresh_token"]

    ref_resp = auth_client.post(
        "/api/auth/refresh",
        json={"refresh_token": old_refresh},
    )
    assert ref_resp.status_code == 200
    new_body = ref_resp.json()
    assert new_body["access_token"] != login_body["access_token"]
    assert new_body["refresh_token"] != old_refresh

    # Novo access token funciona normalmente
    env_resp = auth_client.get(
        "/api/environments",
        headers={"Authorization": f"Bearer {new_body['access_token']}"},
    )
    assert env_resp.status_code == 200

    # Reuso do refresh token antigo deve falhar (rotação + blacklist)
    reuse_resp = auth_client.post(
        "/api/auth/refresh",
        json={"refresh_token": old_refresh},
    )
    assert reuse_resp.status_code == 401


def test_logout_revokes_access_and_optional_refresh_token(auth_client):
    login_body = auth_client.post(
        "/api/auth/login",
        json={"email": "douglas@example.com", "password": "SenhaForte123!"},
    ).json()

    logout_resp = auth_client.post(
        "/api/auth/logout",
        headers={"Authorization": f"Bearer {login_body['access_token']}"},
        json={"refresh_token": login_body["refresh_token"]},
    )
    assert logout_resp.status_code == 200

    # Access token revogado
    env_resp = auth_client.get(
        "/api/environments",
        headers={"Authorization": f"Bearer {login_body['access_token']}"},
    )
    assert env_resp.status_code == 401

    # Refresh token também revogado
    ref_resp = auth_client.post(
        "/api/auth/refresh",
        json={"refresh_token": login_body["refresh_token"]},
    )
    assert ref_resp.status_code == 401
