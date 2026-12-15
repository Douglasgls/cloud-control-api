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


def test_build_policy_enforces_strict_per_container_isolation(db_session):
    user = User(name="Admin", email="admin@acl.test", password_hash="h")
    db_session.add(user)
    db_session.flush()

    env = Environment(id="55feda39-aaaa", name="Prod", user_id=user.id, environment_token_hash="th")
    db_session.add(env)
    db_session.flush()

    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="1", name=f"env_{env.id}")
    db_session.add(hs_user)
    db_session.flush()

    # Dois containers NO MESMO AMBIENTE: FileGator e Postgres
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
    db_session.add_all([ct_fg, ct_pg])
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

    # Cliente do FileGator acessa qualquer porta APENAS do FileGator (nunca do Postgres)
    fg_rule = next(r for r in pushed["acls"] if r["src"] == [fg_cli_tag])
    assert fg_rule == {
        "action": "accept",
        "src": [fg_cli_tag],
        "dst": [f"{fg_ct_tag}:*"],
    }

    # Cliente do Postgres acessa qualquer porta APENAS do Postgres (nunca do FileGator)
    pg_rule = next(r for r in pushed["acls"] if r["src"] == [pg_cli_tag])
    assert pg_rule == {
        "action": "accept",
        "src": [pg_cli_tag],
        "dst": [f"{pg_ct_tag}:*"],
    }

    # Nenhuma regra permite container <-> container
    assert all(r["src"] != [fg_ct_tag] and r["src"] != [pg_ct_tag] for r in pushed["acls"])


def test_sync_policy_handles_headscale_errors_gracefully(db_session):
    fake_client = MagicMock()
    fake_client.set_policy.side_effect = RuntimeError("headscale offline")
    service = HeadscalePolicyService(db_session, client=fake_client)

    result = service.sync_policy()
    assert result["synced"] is False
    assert "headscale offline" in result["error"]

