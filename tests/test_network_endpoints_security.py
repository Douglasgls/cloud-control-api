import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.jwt import create_access_token, create_agent_access_token
from app.db.database import get_db
from app.main import app
from app.models.access_token import AccessToken
from app.models.base import Base
from app.models.environment import Environment
from app.models.network_endpoint import NetworkEndpoint
from app.models.network_endpoint_port import NetworkEndpointPort
from app.models.published_container import PublishedContainer
from app.models.user import User


@pytest.fixture
def seeded_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    db = TestingSessionLocal()
    u1 = User(name="Alice", email="alice@test.com", password_hash="h1")
    u2 = User(name="Bob", email="bob@test.com", password_hash="h2")
    db.add_all([u1, u2])
    db.flush()

    env1 = Environment(id="env-alice", name="Alice Env", user_id=u1.id, environment_token_hash="eh1")
    env2 = Environment(id="env-bob", name="Bob Env", user_id=u2.id, environment_token_hash="eh2")
    db.add_all([env1, env2])
    db.flush()

    ct1 = PublishedContainer(id="ct-a1", environment_id=env1.id, api_local_container_id="la1", name="arquivos", status="running")
    ct2 = PublishedContainer(id="ct-a2", environment_id=env1.id, api_local_container_id="la2", name="banco", status="running")
    ct3 = PublishedContainer(id="ct-b1", environment_id=env2.id, api_local_container_id="lb1", name="segredo-bob", status="running")
    db.add_all([ct1, ct2, ct3])
    db.flush()

    ep1 = NetworkEndpoint(published_container_id=ct1.id, hostname="arquivos", dns_name="arquivos.interno", tailscale_ip="100.64.0.10", status="online")
    ep2 = NetworkEndpoint(published_container_id=ct2.id, hostname="banco", dns_name="banco.interno", tailscale_ip="100.64.0.11", status="online")
    ep3 = NetworkEndpoint(published_container_id=ct3.id, hostname="segredo-bob", dns_name="segredo-bob.interno", tailscale_ip="100.64.0.20", status="online")
    db.add_all([ep1, ep2, ep3])
    db.flush()

    db.add(NetworkEndpointPort(network_endpoint_id=ep1.id, port=8080, protocol="tcp", enabled=True))
    db.add(NetworkEndpointPort(network_endpoint_id=ep3.id, port=5432, protocol="tcp", enabled=True))

    raw_valid = "tok_valid_arquivos"
    raw_expired = "tok_expired_arquivos"
    raw_revoked = "tok_revoked_arquivos"

    db.add_all([
        AccessToken(
            published_container_id=ct1.id,
            api_local_token_id="t-valid",
            token_hash=hashlib.sha256(raw_valid.encode()).hexdigest(),
            active=True,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
        AccessToken(
            published_container_id=ct1.id,
            api_local_token_id="t-expired",
            token_hash=hashlib.sha256(raw_expired.encode()).hexdigest(),
            active=True,
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        ),
        AccessToken(
            published_container_id=ct1.id,
            api_local_token_id="t-revoked",
            token_hash=hashlib.sha256(raw_revoked.encode()).hexdigest(),
            active=False,
            revoked_at=datetime.now(timezone.utc),
        ),
    ])
    db.commit()

    meta = {
        "u1_id": u1.id,
        "u2_id": u2.id,
        "env1_id": env1.id,
        "raw_valid": raw_valid,
        "raw_expired": raw_expired,
        "raw_revoked": raw_revoked,
    }
    db.close()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client, meta
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


def test_network_endpoints_requires_authentication(seeded_client):
    client, _ = seeded_client
    resp = client.get("/api/network/endpoints")
    assert resp.status_code == 401


def test_network_endpoints_rejects_invalid_token(seeded_client):
    client, _ = seeded_client
    r1 = client.get("/api/network/endpoints", headers={"Authorization": "Bearer invalid-token"})
    r2 = client.get("/api/network/endpoints", headers={"X-Access-Token": "invalid-token"})
    assert r1.status_code == 401
    assert r2.status_code == 401


def test_network_endpoints_scopes_to_authenticated_user(seeded_client):
    client, meta = seeded_client
    token_alice = create_access_token(subject=str(meta["u1_id"]))
    resp = client.get("/api/network/endpoints", headers={"Authorization": f"Bearer {token_alice}"})

    assert resp.status_code == 200
    fqdns = {ep["fqdn"] for ep in resp.json()["endpoints"]}
    assert fqdns == {"arquivos.interno", "banco.interno"}
    assert "segredo-bob.interno" not in fqdns


def test_network_endpoints_scopes_to_authenticated_agent(seeded_client):
    client, meta = seeded_client
    agent_jwt = create_agent_access_token(environment_id=meta["env1_id"], user_id=meta["u1_id"])
    resp = client.get("/api/network/endpoints", headers={"Authorization": f"Bearer {agent_jwt}"})

    assert resp.status_code == 200
    fqdns = {ep["fqdn"] for ep in resp.json()["endpoints"]}
    assert fqdns == {"arquivos.interno", "banco.interno"}


def test_network_endpoints_scopes_to_valid_client_access_token(seeded_client):
    client, meta = seeded_client

    # Via X-Access-Token
    r1 = client.get("/api/network/endpoints", headers={"X-Access-Token": meta["raw_valid"]})
    assert r1.status_code == 200
    assert [ep["fqdn"] for ep in r1.json()["endpoints"]] == ["arquivos.interno"]

    # Via Authorization: Bearer <access_token>
    r2 = client.get("/api/network/endpoints", headers={"Authorization": f"Bearer {meta['raw_valid']}"})
    assert r2.status_code == 200
    assert [ep["fqdn"] for ep in r2.json()["endpoints"]] == ["arquivos.interno"]


def test_network_endpoints_rejects_expired_or_revoked_access_token(seeded_client):
    client, meta = seeded_client
    r_exp = client.get("/api/network/endpoints", headers={"X-Access-Token": meta["raw_expired"]})
    r_rev = client.get("/api/network/endpoints", headers={"X-Access-Token": meta["raw_revoked"]})
    assert r_exp.status_code == 401
    assert r_rev.status_code == 401
