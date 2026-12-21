import logging
from datetime import datetime, timezone
from sqlalchemy.orm import Session

from app.dtos.environment_sync import PublishedTailscaleNodeSnapshotDTO
from app.models.published_container import PublishedContainer
from app.models.published_node import PublishedNode
from app.models.provisioning_status import ProvisioningStatus
from app.repositories.published_node_repository import PublishedNodeRepository

logger = logging.getLogger(__name__)


def parse_datetime(val) -> datetime | None:
    if not val:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return None


class PublishedNodeSyncService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.repository = PublishedNodeRepository(db)

    @staticmethod
    def _datetimes_differ(dt1: datetime | None, dt2: datetime | None) -> bool:
        if dt1 is None and dt2 is None:
            return False
        if dt1 is None or dt2 is None:
            return True
        aware1 = dt1 if dt1.tzinfo is not None else dt1.replace(tzinfo=timezone.utc)
        aware2 = dt2 if dt2.tzinfo is not None else dt2.replace(tzinfo=timezone.utc)
        return aware1 != aware2

    def sync_node(self, published_container_id: str, node_dto: PublishedTailscaleNodeSnapshotDTO | None) -> PublishedNode | None:
        existing = self.repository.get_by_container_id(published_container_id)

        if not node_dto:
            if existing and existing.online:
                logger.info(f"Published node for container {published_container_id} went offline (Tailscale removed).")
                self.repository.update(
                    existing,
                    installed=existing.installed,
                    service_running=existing.service_running,
                    version=existing.version,
                    machine_id=existing.machine_id,
                    node_key=existing.node_key,
                    tailscale_ip=existing.tailscale_ip,
                    online=False,
                    last_sync=existing.last_sync
                )
            return existing

        last_sync = parse_datetime(node_dto.last_sync)

        if existing:
            # Check for changes
            has_changes = (
                existing.installed != node_dto.installed or
                existing.service_running != node_dto.service_running or
                existing.version != node_dto.version or
                existing.machine_id != node_dto.machine_id or
                existing.node_key != node_dto.node_key or
                existing.tailscale_ip != node_dto.tailscale_ip or
                existing.online != node_dto.online or
                self._datetimes_differ(existing.last_sync, last_sync)
            )

            if has_changes:
                self.repository.update(
                    existing,
                    installed=node_dto.installed,
                    service_running=node_dto.service_running,
                    version=node_dto.version,
                    machine_id=node_dto.machine_id,
                    node_key=node_dto.node_key,
                    tailscale_ip=node_dto.tailscale_ip,
                    online=node_dto.online,
                    last_sync=last_sync
                )
                logger.info(f"Published node updated for container ID: {published_container_id}")
            else:
                logger.debug(f"Published node synchronized (no changes) for container ID: {published_container_id}")
            result_node = existing
        else:
            new_node = self.repository.create(
                published_container_id=published_container_id,
                installed=node_dto.installed,
                service_running=node_dto.service_running,
                version=node_dto.version,
                machine_id=node_dto.machine_id,
                node_key=node_dto.node_key,
                tailscale_ip=node_dto.tailscale_ip,
                online=node_dto.online,
                last_sync=last_sync
            )
            logger.info(f"Published node created for container ID: {published_container_id}")
            result_node = new_node

        # Rule 7: Update PublishedContainer provisioning_status to CONNECTED if node is fully functional
        is_fully_connected = (
            bool(node_dto.machine_id)
            and bool(node_dto.node_key)
            and bool(node_dto.tailscale_ip)
            and node_dto.online is True
        )
        if is_fully_connected:
            container = self.db.query(PublishedContainer).filter(PublishedContainer.id == published_container_id).first()
            if container:
                if container.provisioning_status != ProvisioningStatus.CONNECTED:
                    logger.info(f"[NODE SYNC] Container '{published_container_id}' node is fully functional. Updating provisioning_status to CONNECTED.")
                    container.provisioning_status = ProvisioningStatus.CONNECTED
                
                # Sync HeadscaleNode entity into headscale_nodes DB table
                try:
                    from app.integrations.headscale.mapper import extract_node_tags
                    from app.services.headscale.node_service import HeadscaleNodeService
                    from app.services.headscale.policy_service import container_acl_tag
                    from app.repositories.headscale_user_repository import HeadscaleUserRepository
                    from app.services.network_endpoint_sync_service import (
                        build_unique_headscale_hostname,
                        sanitize_hostname,
                    )

                    user_repo = HeadscaleUserRepository(self.db)
                    db_user = user_repo.get_by_environment(container.environment_id)
                    if db_user:
                        node_service = HeadscaleNodeService(self.db)
                        expected_ct_tag = container_acl_tag(container.id)
                        all_api_nodes = node_service.list(user=None)
                        api_nodes = [
                            n
                            for n in all_api_nodes
                            if (n.user and n.user.name == db_user.name)
                            or expected_ct_tag in extract_node_tags(n)
                        ]
                        matched_node = self._select_matching_headscale_node(
                            api_nodes=api_nodes,
                            container=container,
                            node_dto=node_dto,
                            unique_hostname=build_unique_headscale_hostname(
                                container.name,
                                container.environment_id,
                                container.container_number,
                            ),
                            friendly_hostname=sanitize_hostname(container.name),
                        )
                        if matched_node is not None:
                            node_service.sync_registered_node(
                                headscale_user_db_id=db_user.id,
                                published_container_id=container.id,
                                headscale_node_id=matched_node.id,
                                machine_key=getattr(matched_node, "machine_key", None),
                                node_key=getattr(matched_node, "node_key", None),
                                hostname=matched_node.name,
                                given_name=matched_node.given_name,
                                registered=True,
                            )
                except Exception as err:
                    logger.warning(f"[NODE SYNC] Optional HeadscaleNode DB sync note: {err}")

        return result_node

    @staticmethod
    def _select_matching_headscale_node(
        *,
        api_nodes: list,
        container: PublishedContainer,
        node_dto: PublishedTailscaleNodeSnapshotDTO,
        unique_hostname: str,
        friendly_hostname: str,
    ):
        """
        Seleciona o nó Headscale mais preciso para o container:
        1) Identidade forte: node_key, machine_key ou tailscale_ip
        2) Hostname único determinístico (<nome>-<ctid>-<env>)
        3) Fallback por nome/given_name priorizando nós online (evita associar nós offline órfãos)
        """
        if not api_nodes:
            return None

        from app.integrations.headscale.mapper import extract_node_tags
        from app.services.headscale.policy_service import container_acl_tag

        def _is_client_node(node) -> bool:
            tags = extract_node_tags(node)
            if any(t.startswith("tag:client-") for t in tags):
                return True
            if any(t.startswith("tag:ct-") for t in tags):
                return False
            raw_name = (getattr(node, "name", "") or "").lower()
            raw_given = (getattr(node, "given_name", "") or "").lower()
            return raw_name.startswith("client-") or raw_given.startswith("client-")

        container_nodes = [n for n in api_nodes if not _is_client_node(n)]
        if not container_nodes:
            return None

        target_ip = (node_dto.tailscale_ip or "").split()[0].strip() if node_dto.tailscale_ip else ""

        # 1. Strong identity match (node_key / machine_key / IP)
        for n in container_nodes:
            if node_dto.node_key and getattr(n, "node_key", None) == node_dto.node_key:
                return n
            if node_dto.machine_id and getattr(n, "machine_key", None) == node_dto.machine_id:
                return n
            ip_list = getattr(n, "ip_addresses", None) or []
            if target_ip and target_ip in ip_list:
                return n

        # 2. Exact container ACL tag match (prefer online)
        expected_ct_tag = container_acl_tag(container.id)
        tag_matches = [n for n in container_nodes if expected_ct_tag in extract_node_tags(n)]
        if tag_matches:
            online_match = next((n for n in tag_matches if getattr(n, "online", False)), None)
            return online_match or tag_matches[0]

        # 3. Unique deterministic Headscale hostname match (prefer online)
        unique_matches = [
            n
            for n in container_nodes
            if (getattr(n, "name", "") or "").lower() == unique_hostname.lower()
            or (getattr(n, "given_name", "") or "").lower() == unique_hostname.lower()
        ]
        if unique_matches:
            online_match = next((n for n in unique_matches if getattr(n, "online", False)), None)
            return online_match or unique_matches[0]

        # 4. Legacy name/given_name match (prefer online)
        name_targets = {container.name.lower(), friendly_hostname.lower()}
        name_matches = [
            n
            for n in container_nodes
            if (getattr(n, "name", "") or "").lower() in name_targets
            or (getattr(n, "given_name", "") or "").lower() in name_targets
        ]
        if name_matches:
            online_match = next((n for n in name_matches if getattr(n, "online", False)), None)
            return online_match or name_matches[0]

        if len(container_nodes) == 1:
            return container_nodes[0]

        return None
