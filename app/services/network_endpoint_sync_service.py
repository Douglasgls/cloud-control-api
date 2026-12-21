import logging
import re
from sqlalchemy.orm import Session

from app.dtos.environment_sync import (
    NetworkEndpointPortSnapshotDTO,
    PublishedContainerSnapshotDTO,
    PublishedTailscaleNodeSnapshotDTO,
)
from app.models.network_endpoint import NetworkEndpoint
from app.repositories.network_endpoint_repository import NetworkEndpointRepository

logger = logging.getLogger(__name__)


def sanitize_hostname(name: str) -> str:
    """Sanitizes container name into RFC 1123 compliant hostname."""
    s = name.lower().strip()
    s = re.sub(r"[^a-z0-9-]", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s or "container"


def build_unique_headscale_hostname(
    container_name: str,
    environment_id: str,
    container_number: int | None = None,
) -> str:
    """
    Gera um hostname globalmente único (RFC 1123, <= 63 chars) para registro no Headscale,
    evitando colisões globais de givenName (-1, -2) entre ambientes distintos.
    Ex.: 'arquivos' + CTID 105 + env '55feda39-...' -> 'arquivos-105-55feda'.
    """
    base = sanitize_hostname(container_name)
    short_env = re.sub(r"[^a-z0-9]", "", (environment_id or "").lower())[:6] or "env"
    suffix = f"{container_number}-{short_env}" if container_number is not None else short_env
    max_base_len = max(1, 63 - len(suffix) - 1)
    trimmed_base = base[:max_base_len].rstrip("-") or "ct"
    return f"{trimmed_base}-{suffix}"


def _resolve_friendly_hostname(
    container_dto: PublishedContainerSnapshotDTO,
    environment_id: str | None = None,
) -> str:
    """
    Resolve o hostname amigável para o catálogo .interno sem propagar sufixos
    incrementais do Headscale (-1, -2) nem o identificador único do Headscale.
    """
    name_slug = sanitize_hostname(container_dto.name) if container_dto.name else ""

    if container_dto.hostname:
        provided = sanitize_hostname(container_dto.hostname)
        if name_slug:
            # Defesa em profundidade: nunca aceitar hostname de cliente (client-*) para o endpoint do container
            if provided.startswith("client-"):
                return name_slug
            # Se o hostname veio com sufixo de colisão do Headscale (<nome>-1, <nome>-2)
            # ou com o formato único (<nome>-<ctid>-<env>), preserva o nome amigável.
            if re.fullmatch(rf"{re.escape(name_slug)}-\d+", provided):
                return name_slug
            if environment_id:
                unique_hs = build_unique_headscale_hostname(
                    container_dto.name,
                    environment_id,
                    container_dto.container_number,
                )
                if provided == unique_hs:
                    return name_slug
        return provided

    if name_slug:
        return name_slug

    if container_dto.tailscale and container_dto.tailscale.hostname:
        return sanitize_hostname(container_dto.tailscale.hostname)

    return "container"


def derive_dns_name(hostname: str) -> str:
    """Derives standard logical FQDN for the platform namespace."""
    return f"{hostname}.interno"


class NetworkEndpointSyncService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.repository = NetworkEndpointRepository(db)

    def sync_container_endpoint(
        self,
        published_container_id: str,
        container_dto: PublishedContainerSnapshotDTO,
        *,
        environment_id: str | None = None,
        friendly_hostname_override: str | None = None,
    ) -> NetworkEndpoint | None:
        # Resolve friendly hostname (immune to Headscale -1/-2 collision suffixes)
        if friendly_hostname_override:
            hostname = sanitize_hostname(friendly_hostname_override)
        else:
            hostname = _resolve_friendly_hostname(container_dto, environment_id=environment_id)
        expected_dns_name = derive_dns_name(hostname)

        # Validate dns_name
        provided_dns_name = container_dto.dns_name
        if not provided_dns_name and container_dto.tailscale and container_dto.tailscale.dns_name:
            provided_dns_name = container_dto.tailscale.dns_name

        if provided_dns_name and provided_dns_name.lower() != expected_dns_name.lower():
            logger.warning(
                f"[NETWORK ENDPOINT] Mismatched dns_name '{provided_dns_name}' for hostname '{hostname}'. "
                f"Enforcing normalized domain '{expected_dns_name}'."
            )
        dns_name = expected_dns_name

        # Determine tailscale_ip & status
        tailscale_ip = None
        status = "offline"

        if container_dto.tailscale:
            tailscale_ip = container_dto.tailscale.tailscale_ip
            if container_dto.tailscale.online and (container_dto.status or "").lower() == "running":
                status = "online"
            elif container_dto.tailscale.online:
                status = "online"

        # Determine ports
        ports_dto: list[NetworkEndpointPortSnapshotDTO] = []
        if container_dto.ports:
            ports_dto = container_dto.ports
        elif container_dto.tailscale and container_dto.tailscale.ports:
            ports_dto = container_dto.tailscale.ports

        # Find existing endpoint
        existing = self.repository.get_by_container_id(published_container_id)
        conflict = self.repository.get_by_dns_name(dns_name)

        if conflict and existing and conflict.id != existing.id:
            logger.info(f"[NETWORK ENDPOINT] Deleting conflicting endpoint '{dns_name}' (id: {conflict.id})")
            self.db.delete(conflict)
            self.db.flush()
            conflict = None

        if not existing and conflict:
            logger.info(f"[NETWORK ENDPOINT] Reassigning endpoint '{dns_name}' to container {published_container_id}")
            conflict.published_container_id = published_container_id
            existing = conflict

        if existing:
            # Update endpoint attributes
            self.repository.update(
                existing,
                hostname=hostname,
                dns_name=dns_name,
                tailscale_ip=tailscale_ip or existing.tailscale_ip,
                status=status,
            )
            self.repository.sync_ports(existing, ports_dto)
            logger.info(f"[NETWORK ENDPOINT] Updated endpoint '{dns_name}' ({status}) for container {published_container_id}")
            return existing
        else:
            # Create new endpoint
            new_endpoint = self.repository.create(
                published_container_id=published_container_id,
                hostname=hostname,
                dns_name=dns_name,
                tailscale_ip=tailscale_ip,
                status=status,
            )
            self.repository.sync_ports(new_endpoint, ports_dto)
            logger.info(f"[NETWORK ENDPOINT] Created endpoint '{dns_name}' ({status}) for container {published_container_id}")
            return new_endpoint
