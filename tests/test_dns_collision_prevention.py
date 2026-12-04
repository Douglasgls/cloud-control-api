import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.dtos.environment_sync import (
    PublishedContainerSnapshotDTO,
    PublishedTailscaleNodeSnapshotDTO,
)
from app.models.base import Base
from app.models.environment import Environment
from app.models.headscale_node import HeadscaleNode
from app.models.headscale_user import HeadscaleUser
from app.models.provisioning_status import ProvisioningStatus
from app.models.published_container import PublishedContainer
from app.models.user import User
from app.services.headscale.headscale_state_sync_service import HeadscaleStateSyncService
from app.services.headscale.provisioning_orchestrator import ProvisioningOrchestrator
from app.services.network_endpoint_sync_service import (
    NetworkEndpointSyncService,
    build_unique_headscale_hostname,
)
from app.services.published_container_sync_service import PublishedContainerSyncService
from app.services.published_node_sync_service import PublishedNodeSyncService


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


def test_build_unique_headscale_hostname_prevents_cross_env_collisions():
    h1 = build_unique_headscale_hostname("arquivos", "29fd503a-1111-2222-3333-444444444444", 101)
    h2 = build_unique_headscale_hostname("arquivos", "55feda39-aaaa-bbbb-cccc-dddddddddddd", 101)

    assert h1 == "arquivos-101-29fd50"
    assert h2 == "arquivos-101-55feda"
    assert h1 != h2

    # Garante limite RFC 1123 de 63 caracteres mesmo para nomes gigantes
    long_h = build_unique_headscale_hostname("a" * 80, "55feda39-aaaa", 105)
    assert len(long_h) <= 63
    assert long_h.endswith("-105-55feda")


def test_network_endpoint_keeps_friendly_interno_dns_despite_headscale_suffix(db_session):
    user = User(name="U", email="u@test.com", password_hash="h")
    db_session.add(user)
    db_session.flush()
    env = Environment(id="55feda39-aaaa", name="Env 2", user_id=user.id, environment_token_hash="th")
    db_session.add(env)
    db_session.flush()
    ct = PublishedContainer(
        id="ct-1",
        environment_id=env.id,
        api_local_container_id="local-1",
        container_number=105,
        name="arquivos",
        status="running",
    )
    db_session.add(ct)
    db_session.commit()

    # Caso 1: Headscale devolveu sufixo de colisão 'arquivos-1' no hostname/tailscale
    dto_collision = PublishedContainerSnapshotDTO(
        api_local_container_id="local-1",
        container_number=105,
        name="arquivos",
        hostname="arquivos-1",
        status="running",
        tailscale=PublishedTailscaleNodeSnapshotDTO(
            installed=True,
            service_running=True,
            tailscale_ip="100.64.0.7",
            online=True,
            hostname="arquivos-1",
        ),
    )
    ep = NetworkEndpointSyncService(db_session).sync_container_endpoint(
        ct.id, dto_collision, environment_id=env.id
    )
    db_session.commit()

    assert ep.hostname == "arquivos"
    assert ep.dns_name == "arquivos.interno"
    assert ep.tailscale_ip == "100.64.0.7"

    # Caso 2: Agente usou hostname único 'arquivos-105-55feda' no Tailscale
    unique_hs = build_unique_headscale_hostname("arquivos", env.id, 105)
    dto_unique = PublishedContainerSnapshotDTO(
        api_local_container_id="local-1",
        container_number=105,
        name="arquivos",
        hostname=unique_hs,
        status="running",
        tailscale=PublishedTailscaleNodeSnapshotDTO(
            installed=True,
            service_running=True,
            tailscale_ip="100.64.0.8",
            online=True,
            hostname=unique_hs,
        ),
    )
    ep2 = NetworkEndpointSyncService(db_session).sync_container_endpoint(
        ct.id, dto_unique, environment_id=env.id
    )
    db_session.commit()

    assert ep2.hostname == "arquivos"
    assert ep2.dns_name == "arquivos.interno"
    assert ep2.tailscale_ip == "100.64.0.8"


def test_published_node_sync_matches_by_strong_identity_over_offline_duplicate():
    container = SimpleNamespace(id="ct-1", environment_id="55feda39-aaaa", container_number=105, name="arquivos")
    node_dto = PublishedTailscaleNodeSnapshotDTO(
        installed=True,
        service_running=True,
        machine_id="mkey-new",
        node_key="nkey-new",
        tailscale_ip="100.64.0.7",
        online=True,
    )
    stale_offline = SimpleNamespace(
        id="4", name="arquivos", given_name="arquivos", machine_key="mkey-old", node_key="nkey-old",
        ip_addresses=["100.64.0.4"], online=False,
    )
    active_online = SimpleNamespace(
        id="7", name="arquivos", given_name="arquivos-1", machine_key="mkey-new", node_key="nkey-new",
        ip_addresses=["100.64.0.7"], online=True,
    )

    matched = PublishedNodeSyncService._select_matching_headscale_node(
        api_nodes=[stale_offline, active_online],
        container=container,
        node_dto=node_dto,
        unique_hostname="arquivos-105-55feda",
        friendly_hostname="arquivos",
    )
    assert matched is active_online


def test_headscale_state_sync_preserves_logical_hostname_separate_from_given_name(db_session):
    user = User(name="U", email="u2@test.com", password_hash="h")
    db_session.add(user)
    db_session.flush()
    env = Environment(id="55feda39-aaaa", name="Env", user_id=user.id, environment_token_hash="th2")
    db_session.add(env)
    db_session.flush()
    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="2", name=f"env_{env.id}")
    db_session.add(hs_user)
    db_session.commit()

    api_node = SimpleNamespace(
        id="7",
        name="arquivos",
        givenName="arquivos-1",
        machineKey="mkey-7",
        nodeKey="nkey-7",
        ipAddresses=["100.64.0.7"],
        online=True,
        lastSeen=None,
        expiry=None,
        invalid=False,
        user=SimpleNamespace(name=f"env_{env.id}"),
    )
    fake_client = MagicMock()
    fake_client.list_nodes.return_value = SimpleNamespace(nodes=[api_node])

    service = HeadscaleStateSyncService(db_session, client=fake_client)
    summary = asyncio.run(service.sync())

    assert summary["created"] == 1
    saved = db_session.query(HeadscaleNode).filter_by(headscale_node_id="7").first()
    assert saved is not None
    assert saved.hostname == "arquivos"
    assert saved.given_name == "arquivos-1"


def test_provisioning_orchestrator_sends_unique_hostname_and_cleans_stale_on_reset(db_session):
    user = User(name="U", email="u3@test.com", password_hash="h")
    db_session.add(user)
    db_session.flush()
    env = Environment(
        id="55feda39-aaaa",
        name="Env",
        user_id=user.id,
        environment_token_hash="th3",
        status_online=True,
    )
    db_session.add(env)
    db_session.flush()
    ct = PublishedContainer(
        id="ct-reset",
        environment_id=env.id,
        api_local_container_id="local-105",
        container_number=105,
        name="arquivos",
        status="running",
        provisioning_status=ProvisioningStatus.CONNECTED,  # sem published_node -> RESET_AND_PROVISION
    )
    db_session.add(ct)
    db_session.commit()

    mock_prov = MagicMock()
    mock_prov.ensure_environment_user.return_value = SimpleNamespace(id="hsu-1", name=f"env_{env.id}")
    mock_prov.ensure_container_preauth_key.return_value = SimpleNamespace(key_name="hskey-abc")

    mock_cm = MagicMock()
    mock_cm.is_connected.return_value = True
    mock_cm.send = AsyncMock()

    orchestrator = ProvisioningOrchestrator(db_session, connection_manager=mock_cm, provisioning_service=mock_prov)
    provisioned = asyncio.run(orchestrator.orchestrate(env.id))

    assert provisioned == [ct.id]
    mock_prov.remove_container.assert_called_once_with(ct.id)
    sent_msg = mock_cm.send.call_args.args[1]
    assert sent_msg.payload["tailscale_hostname"] == "arquivos-105-55feda"


def test_container_sync_disambiguates_duplicate_names_within_same_environment(db_session):
    user = User(name="U", email="u4@test.com", password_hash="h")
    db_session.add(user)
    db_session.flush()
    env = Environment(id="env-dup", name="Env Dup", user_id=user.id, environment_token_hash="th4")
    db_session.add(env)
    db_session.commit()

    dtos = [
        PublishedContainerSnapshotDTO(
            api_local_container_id="local-105",
            container_number=105,
            name="arquivos",
            status="running",
            tailscale=PublishedTailscaleNodeSnapshotDTO(
                installed=True, service_running=True, tailscale_ip="100.64.0.10", online=True
            ),
        ),
        PublishedContainerSnapshotDTO(
            api_local_container_id="local-106",
            container_number=106,
            name="arquivos",
            status="running",
            tailscale=PublishedTailscaleNodeSnapshotDTO(
                installed=True, service_running=True, tailscale_ip="100.64.0.11", online=True
            ),
        ),
    ]

    containers = PublishedContainerSyncService(db_session).sync_containers(env.id, dtos)
    db_session.commit()

    dns_names = {c.network_endpoint.dns_name for c in containers}
    assert dns_names == {"arquivos.interno", "arquivos-106.interno"}
