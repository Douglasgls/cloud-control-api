import logging
from sqlalchemy.orm import Session

from app.dtos.environment_sync import PublishedContainerSnapshotDTO
from app.models.published_container import PublishedContainer
from app.repositories.published_container_repository import PublishedContainerRepository
from app.services.published_node_sync_service import PublishedNodeSyncService
from app.services.access_token_sync_service import AccessTokenSyncService
from app.services.network_endpoint_sync_service import (
    NetworkEndpointSyncService,
    _resolve_friendly_hostname,
    sanitize_hostname,
)

logger = logging.getLogger(__name__)


class PublishedContainerSyncService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.repository = PublishedContainerRepository(db)
        self.node_sync_service = PublishedNodeSyncService(db)
        self.token_sync_service = AccessTokenSyncService(db)
        self.endpoint_sync_service = NetworkEndpointSyncService(db)

    def sync_containers(self, environment_id: str, containers_dto: list[PublishedContainerSnapshotDTO]) -> list[PublishedContainer]:
        synced_containers = []
        incoming_api_ids = {dto.api_local_container_id for dto in containers_dto}

        # 1. Expurgo de Contêineres Órfãos
        existing_containers = self.repository.list_by_environment(environment_id)
        orphaned_containers = [
            c for c in existing_containers 
            if c.api_local_container_id not in incoming_api_ids
        ]
        
        if orphaned_containers:
            from app.services.container_cleanup_service import ContainerCleanupService
            cleanup_service = ContainerCleanupService(self.db)
            cleanup_service.cleanup_orphaned_containers(environment_id, orphaned_containers)

        seen_friendly_hostnames: set[str] = set()

        for container_dto in containers_dto:
            existing = self.repository.get_by_api_local_id(environment_id, container_dto.api_local_container_id)

            if existing:
                has_changes = (
                    existing.name != container_dto.name or
                    existing.container_number != container_dto.container_number or
                    existing.status != container_dto.status
                )

                if has_changes:
                    self.repository.update(
                        existing,
                        name=container_dto.name,
                        container_number=container_dto.container_number,
                        status=container_dto.status
                    )
                    logger.info(
                        f"Published container updated: {container_dto.api_local_container_id} "
                        f"({container_dto.name})"
                    )
                else:
                    logger.debug(
                        f"Published container synchronized (no changes): {container_dto.api_local_container_id} "
                        f"({container_dto.name})"
                    )
                container = existing
            else:
                container = self.repository.create(
                    environment_id=environment_id,
                    api_local_id=container_dto.api_local_container_id,
                    name=container_dto.name,
                    container_number=container_dto.container_number,
                    status=container_dto.status
                )
                logger.info(
                    f"Published container created: {container_dto.api_local_container_id} "
                    f"({container_dto.name})"
                )

            # Sync Node associated with this Container
            self.node_sync_service.sync_node(container.id, container_dto.tailscale)

            # Enforce friendly hostname uniqueness within the same environment
            friendly_hostname = _resolve_friendly_hostname(container_dto, environment_id=environment_id)
            if friendly_hostname in seen_friendly_hostnames:
                suffix = (
                    str(container_dto.container_number)
                    if container_dto.container_number is not None
                    else sanitize_hostname(container_dto.api_local_container_id)[:6]
                )
                disambiguated = sanitize_hostname(f"{friendly_hostname}-{suffix}")
                logger.warning(
                    f"[CONTAINER SYNC] Duplicate friendly hostname '{friendly_hostname}' in environment "
                    f"'{environment_id}' for container '{container_dto.api_local_container_id}'. "
                    f"Disambiguating to '{disambiguated}'."
                )
                friendly_hostname = disambiguated
            seen_friendly_hostnames.add(friendly_hostname)

            # Sync NetworkEndpoint associated with this Container
            self.endpoint_sync_service.sync_container_endpoint(
                container.id,
                container_dto,
                environment_id=environment_id,
                friendly_hostname_override=friendly_hostname,
            )

            # Sync Access Tokens associated with this Container
            self.token_sync_service.sync_tokens(container.id, container_dto.access_tokens)

            synced_containers.append(container)

        return synced_containers
