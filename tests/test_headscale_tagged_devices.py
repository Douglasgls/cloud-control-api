import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.integrations.headscale.dto import HeadscaleNodeDTO, HeadscaleNodeListDTO, HeadscaleNodeUserDTO, HeadscaleUserListDTO
from app.integrations.headscale.mapper import HeadscaleMapper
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
from app.realtime.handlers.node_sync import _fetch_headscale_nodes_for_environment
from app.services.headscale.garbage_collector_service import HeadscaleGarbageCollectorService
from app.services.headscale.headscale_state_sync_service import HeadscaleStateSyncService
from app.services.headscale.policy_service import client_acl_tag, container_acl_tag


@pytest.fixture
def db_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    yield TestingSessionLocal
    Base.metadata.drop_all(bind=engine)


def test_headscale_v029_node_dto_accepts_null_user_and_tags_field():
    payload = {
        "nodes": [
            {
                "id": "11",
                "name": "filegator-100-b2aab5",
                "givenName": "filegator-100-b2aab5",
                "user": None,
                "machineKey": "mkey-11",
                "nodeKey": "nkey-11",
                "ipAddresses": ["100.64.0.1", "fd7a:115c:a1e0::1"],
                "online": True,
                "tags": ["tag:ct-34ef1dc7d540"],
                "lastSeen": "2026-12-15T23:59:25Z",
            }
        ]
    }
    dto_list = HeadscaleNodeListDTO.model_validate(payload)
    assert len(dto_list.nodes) == 1
    mapped = HeadscaleMapper.to_node(dto_list.nodes[0])
    assert mapped.user.name == "tagged-devices"
    assert "tag:ct-34ef1dc7d540" in mapped.valid_tags


def test_state_sync_resolves_tagged_devices_updates_online_creates_client_and_notifies_ws(db_factory):
    db = db_factory()
    user = User(name="Douglas", email="douglas@test.com", password_hash="h")
    db.add(user)
    db.flush()

    env = Environment(id="env-1", user_id=user.id, name="homelab", environment_token_hash="eh")
    db.add(env)
    db.flush()

    hs_user = HeadscaleUser(environment_id=env.id, headscale_user_id="1", name="env_env-1")
    db.add(hs_user)
    db.flush()

    ct = PublishedContainer(
        id="34ef1dc7-d540-4000-8000-000000000001",
        environment_id=env.id,
        api_local_container_id="local-100",
        container_number=100,
        name="filegator",
        status="running",
    )
    db.add(ct)
    db.flush()

    # Nó do container já estava no banco como offline
    existing_ct_node = HeadscaleNode(
        headscale_user_id=hs_user.id,
        published_container_id=ct.id,
        headscale_node_id="11",
        hostname="filegator-100-b2aab5",
        tailscale_ip="100.64.0.1",
        online=False,
    )
    db.add(existing_ct_node)

    hs_key = HeadscalePreAuthKey(
        headscale_user_id=hs_user.id,
        published_container_id=ct.id,
        headscale_key_id="k-1",
        key_name="hskey-1",
    )
    db.add(hs_key)
    db.flush()

    token = AccessToken(
        published_container_id=ct.id,
        api_local_token_id="tok-1",
        token_hash="thash-1",
    )
    db.add(token)
    db.flush()

    pending_conn = Connection(
        published_container_id=ct.id,
        access_token_id=token.id,
        headscale_preauth_key_id=hs_key.id,
        status=ConnectionStatus.PENDING,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db.add(pending_conn)
    db.commit()

    fake_client = MagicMock()
    fake_client.list_nodes.return_value = HeadscaleNodeListDTO(
        nodes=[
            HeadscaleNodeDTO(
                id="11",
                name="filegator-100-b2aab5",
                givenName="filegator-100-b2aab5",
                user=None,
                ipAddresses=["100.64.0.1"],
                online=True,
                tags=[container_acl_tag(ct.id)],
            ),
            HeadscaleNodeDTO(
                id="12",
                name="client-filegator",
                givenName="client-filegator",
                user=HeadscaleNodeUserDTO(id="", name="tagged-devices"),
                ipAddresses=["100.64.0.2"],
                online=True,
                tags=[client_acl_tag(ct.id)],
            ),
        ]
    )

    ws_manager = MagicMock()
    ws_manager.is_connected.return_value = True
    ws_manager.send = AsyncMock()

    svc = HeadscaleStateSyncService(db, client=fake_client, connection_manager=ws_manager)
    result = asyncio.run(svc.sync())

    assert result["updated"] == 1
    assert result["created"] == 1
    assert result["connections_bound"] == 1
    assert result["events_sent"] == 1

    db.refresh(existing_ct_node)
    assert existing_ct_node.online is True

    client_node = db.query(HeadscaleNode).filter_by(headscale_node_id="12").first()
    assert client_node is not None
    assert client_node.online is True
    # Nó de cliente NUNCA deve ser vinculado a published_container_id
    assert client_node.published_container_id is None

    db.refresh(pending_conn)
    assert pending_conn.headscale_node_id == client_node.id

    ws_manager.send.assert_awaited_once()
    sent_msg = ws_manager.send.await_args.args[1]
    assert sent_msg.payload["environment_id"] == env.id
    deltas_by_id = {d["headscale_node_id"]: d for d in sent_msg.payload["deltas"]}
    assert deltas_by_id["11"]["proxmox_container_id"] == 100
    assert deltas_by_id["12"]["proxmox_container_id"] is None
    db.close()


def test_published_node_sync_ignores_client_nodes_and_matches_tagged_container():
    from types import SimpleNamespace
    from app.dtos.environment_sync import PublishedTailscaleNodeSnapshotDTO
    from app.services.published_node_sync_service import PublishedNodeSyncService

    ct = SimpleNamespace(
        id="34ef1dc7-d540-4000-8000-000000000001",
        environment_id="env-1",
        name="filegator",
        container_number=100,
    )
    node_dto = PublishedTailscaleNodeSnapshotDTO(
        hostname="filegator-100-b2aab5",
        tailscale_ip="100.64.0.1",
        online=True,
        installed=True,
        service_running=True,
    )
    client_node = HeadscaleMapper.to_node(
        HeadscaleNodeDTO(
            id="12",
            name="client-filegator",
            givenName="client-filegator",
            user=None,
            ipAddresses=["100.64.0.2"],
            online=True,
            tags=[client_acl_tag(ct.id)],
        )
    )
    ct_node = HeadscaleMapper.to_node(
        HeadscaleNodeDTO(
            id="11",
            name="filegator-100-b2aab5",
            givenName="filegator-100-b2aab5",
            user=None,
            ipAddresses=["100.64.0.1"],
            online=True,
            tags=[container_acl_tag(ct.id)],
        )
    )

    # Apenas nó de cliente presente: NÃO pode cair no fallback len == 1
    assert (
        PublishedNodeSyncService._select_matching_headscale_node(
            api_nodes=[client_node],
            container=ct,
            node_dto=node_dto,
            unique_hostname="filegator-100-b2aab5",
            friendly_hostname="filegator",
        )
        is None
    )

    # Com ambos presentes, seleciona exclusivamente o nó do container
    matched = PublishedNodeSyncService._select_matching_headscale_node(
        api_nodes=[client_node, ct_node],
        container=ct,
        node_dto=node_dto,
        unique_hostname="filegator-100-b2aab5",
        friendly_hostname="filegator",
    )
    assert matched is not None
    assert matched.id == "11"


def test_network_endpoint_friendly_hostname_never_accepts_client_prefix():
    from app.dtos.environment_sync import PublishedContainerSnapshotDTO
    from app.services.network_endpoint_sync_service import _resolve_friendly_hostname

    dto = PublishedContainerSnapshotDTO(
        id="local-100",
        container_number=100,
        name="filegator",
        hostname="client-filegator",
        status="running",
    )
    assert _resolve_friendly_hostname(dto, environment_id="b2aab5f3-9af9-4284-b32b-483ca76526ea") == "filegator"


def test_node_sync_handler_returns_tagged_devices_for_environment_only(db_factory):
    db = db_factory()
    user = User(name="Douglas", email="douglas@test.com", password_hash="h")
    db.add(user)
    db.flush()

    env1 = Environment(id="env-1", user_id=user.id, name="env1", environment_token_hash="h1")
    env2 = Environment(id="env-2", user_id=user.id, name="env2", environment_token_hash="h2")
    db.add_all([env1, env2])
    db.flush()

    db.add_all([
        HeadscaleUser(environment_id="env-1", headscale_user_id="1", name="env_env-1"),
        HeadscaleUser(environment_id="env-2", headscale_user_id="2", name="env_env-2"),
    ])
    ct1_id = "ct-aaa111111111"
    ct2_id = "ct-bbb222222222"
    ct1 = PublishedContainer(id=ct1_id, environment_id="env-1", api_local_container_id="1", name="fg", status="running")
    ct2 = PublishedContainer(id=ct2_id, environment_id="env-2", api_local_container_id="2", name="pg", status="running")
    db.add_all([ct1, ct2])
    db.commit()
    db.close()

    all_mapped_nodes = [
        HeadscaleMapper.to_node(HeadscaleNodeDTO(id="11", name="fg", user=None, online=True, tags=[container_acl_tag(ct1_id)])),
        HeadscaleMapper.to_node(HeadscaleNodeDTO(id="12", name="client-fg", user=None, online=True, tags=[client_acl_tag(ct1_id)])),
        HeadscaleMapper.to_node(HeadscaleNodeDTO(id="21", name="pg", user=None, online=True, tags=[container_acl_tag(ct2_id)])),
    ]

    with (
        patch("app.realtime.handlers.node_sync.SessionLocal", db_factory),
        patch("app.realtime.handlers.node_sync.HeadscaleNodeService") as mock_svc,
    ):
        mock_svc.return_value.list.return_value = all_mapped_nodes
        _, env1_nodes = _fetch_headscale_nodes_for_environment("env-1")

    assert {n.id for n in env1_nodes} == {"11", "12"}


def test_garbage_collector_removes_offline_orphan_tagged_device(db_factory):
    db = db_factory()
    old_seen = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    fake_client = MagicMock()
    fake_client.list_users.return_value = HeadscaleUserListDTO(users=[])
    fake_client.list_nodes.return_value = HeadscaleNodeListDTO(
        nodes=[
            HeadscaleNodeDTO(
                id="13",
                name="client-filegator-1",
                givenName="client-filegator-1",
                user=None,
                ipAddresses=["100.64.0.3"],
                online=False,
                tags=["tag:client-deadbeef0000"],
                lastSeen=old_seen,
            )
        ]
    )

    gc = HeadscaleGarbageCollectorService(db, client=fake_client, grace_minutes=10)
    summary = gc.collect()

    assert summary["orphan_headscale_nodes_deleted"] == 1
    fake_client.delete_node.assert_called_once_with("13")
    db.close()
