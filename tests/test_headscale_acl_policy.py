import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.base import Base
from app.models.environment import Environment
from app.models.headscale_user import HeadscaleUser
from app.models.network_endpoint import NetworkEndpoint
from app.models.network_endpoint_port import NetworkEndpointPort
from app.models.published_container import PublishedContainer
from app.models.user import User
from app.services.headscale.policy_service import (
    HeadscalePolicyService,
    client_acl_tag,
    container_acl_tag,
)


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


def test_acl_tags_are_deterministic_and_isolated():
    ct_tag = container_acl_tag("e6a119ca-cdee-47e8-8ac3-5e7188537718")
    cli_tag = client_acl_tag("e6a119ca-cdee-47e8-8ac3-5e7188537718")
    assert ct_tag == "tag:ct-e6a119cacdee"
    assert cli_tag == "tag:client-e6a119cacdee"
    assert ct_tag != cli_tag


def test_build_policy_enforces_origin_destination_and_port_isolation(db_session):
    user = User(name="Admin", email="admin@acl.test", password_hash="h")
    db_session.add(user)
    db_session.flush()

    env = Environment(id="55feda39-aaaa", name="Prod", user_id=user.id, environment_token_hash="th")
    db_session.add(env)
    db_session.flush()

    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="1", name=f"env_{env.id}")
    db_session.add(hs_user)
    db_session.flush()

    # Dois containers NO MESMO AMBIENTE: FileGator (:8080) e Postgres (:5432)
    ct_fg = PublishedContainer(
        id="aaaa1111-0000-0000-0000-000000000001",
        environment_id=env.id,
        api_local_container_id="l-fg",
        name="filegator",
        status="running",
    )
    ct_pg = PublishedContainer(
        id="bbbb2222-0000-0000-0000-000000000002",
        environment_id=env.id,
        api_local_container_id="l-pg",
        name="postgres",
        status="running",
    )
    # Container sem portas habilitadas (não deve ganhar regra accept -> default deny)
    ct_no_ports = PublishedContainer(
        id="cccc3333-0000-0000-0000-000000000003",
        environment_id=env.id,
        api_local_container_id="l-np",
        name="privado",
        status="running",
    )
    db_session.add_all([ct_fg, ct_pg, ct_no_ports])
    db_session.flush()

    ep_fg = NetworkEndpoint(published_container_id=ct_fg.id, hostname="filegator", dns_name="filegator.interno", status="online")
    ep_pg = NetworkEndpoint(published_container_id=ct_pg.id, hostname="postgres", dns_name="postgres.interno", status="online")
    ep_np = NetworkEndpoint(published_container_id=ct_no_ports.id, hostname="privado", dns_name="privado.interno", status="online")
    db_session.add_all([ep_fg, ep_pg, ep_np])
    db_session.flush()

    db_session.add_all([
        NetworkEndpointPort(network_endpoint_id=ep_fg.id, port=8080, protocol="tcp", enabled=True),
        NetworkEndpointPort(network_endpoint_id=ep_fg.id, port=22, protocol="tcp", enabled=False),  # desabilitada!
        NetworkEndpointPort(network_endpoint_id=ep_pg.id, port=5432, protocol="tcp", enabled=True),
    ])
    db_session.commit()

    fake_client = MagicMock()
    service = HeadscalePolicyService(db_session, client=fake_client)
    result = service.sync_policy()

    assert result["synced"] is True
    assert result["rules"] == 2
    fake_client.set_policy.assert_called_once()

    pushed = json.loads(fake_client.set_policy.call_args.args[0])
    fg_ct_tag = container_acl_tag(ct_fg.id)
    fg_cli_tag = client_acl_tag(ct_fg.id)
    pg_ct_tag = container_acl_tag(ct_pg.id)
    pg_cli_tag = client_acl_tag(ct_pg.id)

    # tagOwners vinculados ao usuário env_<id>@
    assert pushed["tagOwners"][fg_ct_tag] == [f"env_{env.id}@"]
    assert pushed["tagOwners"][fg_cli_tag] == [f"env_{env.id}@"]

    # Regra do FileGator permite APENAS porta 8080 (não permite :22 desabilitada nem Postgres :5432)
    fg_rule = next(r for r in pushed["acls"] if r["src"] == [fg_cli_tag])
    assert fg_rule == {
        "action": "accept",
        "src": [fg_cli_tag],
        "dst": [f"{fg_ct_tag}:8080"],
    }

    # Regra do Postgres permite APENAS clientes do Postgres na porta 5432
    pg_rule = next(r for r in pushed["acls"] if r["src"] == [pg_cli_tag])
    assert pg_rule == {
        "action": "accept",
        "src": [pg_cli_tag],
        "dst": [f"{pg_ct_tag}:5432"],
    }

    # Container sem portas não possui nenhuma regra accept
    np_cli_tag = client_acl_tag(ct_no_ports.id)
    assert all(r["src"] != [np_cli_tag] for r in pushed["acls"])


def test_sync_policy_handles_headscale_errors_gracefully(db_session):
    fake_client = MagicMock()
    fake_client.set_policy.side_effect = RuntimeError("headscale offline")
    service = HeadscalePolicyService(db_session, client=fake_client)

    result = service.sync_policy()
    assert result["synced"] is False
    assert "headscale offline" in result["error"]
