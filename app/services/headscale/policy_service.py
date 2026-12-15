import json
import logging
import re
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.core.config import get_settings
from app.integrations.headscale import IHeadscaleClient, RestHeadscaleClient
from app.models.headscale_user import HeadscaleUser
from app.models.network_endpoint import NetworkEndpoint
from app.models.published_container import PublishedContainer

logger = logging.getLogger(__name__)


def _short_container_id(published_container_id: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]", "", (published_container_id or "").lower())
    return cleaned[:12] or "container"


def container_acl_tag(published_container_id: str) -> str:
    """Tag ACL atribuída ao container publicado (destino)."""
    return f"tag:ct-{_short_container_id(published_container_id)}"


def client_acl_tag(published_container_id: str) -> str:
    """Tag ACL atribuída aos clientes autorizados exclusivamente para este container (origem)."""
    return f"tag:client-{_short_container_id(published_container_id)}"


class HeadscalePolicyService:
    """
    Constrói e sincroniza políticas ACL granulares (origem -> destino:porta) no Headscale
    usando `policy.mode: database` (`PUT /api/v1/policy`).

    Modelo de menor privilégio (default-deny):
    - Cada container recebe a tag `tag:ct-<id>` e seus clientes autorizados `tag:client-<id>`.
    - Uma regra `accept` só é gerada para as portas explicitamente publicadas e habilitadas
      no `NetworkEndpoint` do container (ex.: `tag:client-abc` -> `tag:ct-abc:8080`).
    - Comunicação lateral para outros containers ou outras portas do mesmo ambiente fica bloqueada.
    """

    def __init__(self, db: Session, client: Optional[IHeadscaleClient] = None) -> None:
        self.db = db
        if client is not None:
            self.client = client
        else:
            settings = get_settings()
            self.client = RestHeadscaleClient(
                base_url=settings.headscale_url,
                api_key=settings.headscale_api_key,
                timeout=float(settings.headscale_timeout),
            )

    def build_policy(self) -> dict[str, Any]:
        """Monta o documento HuJSON/JSON de política ACL a partir do estado atual no PostgreSQL."""
        stmt = (
            select(PublishedContainer)
            .options(
                joinedload(PublishedContainer.network_endpoint).joinedload(NetworkEndpoint.ports),
            )
        )
        containers = list(self.db.scalars(stmt).unique().all())

        hs_users_by_env = {
            u.environment_id: u.name
            for u in self.db.scalars(select(HeadscaleUser)).all()
        }

        tag_owners: dict[str, list[str]] = {}
        acls: list[dict[str, Any]] = []

        for ct in containers:
            owner_user = hs_users_by_env.get(ct.environment_id) or f"env_{ct.environment_id}"
            owner_ref = f"{owner_user}@"
            ct_tag = container_acl_tag(ct.id)
            cli_tag = client_acl_tag(ct.id)

            tag_owners[ct_tag] = [owner_ref]
            tag_owners[cli_tag] = [owner_ref]

            endpoint = ct.network_endpoint
            if not endpoint or not endpoint.ports:
                continue

            enabled_ports = sorted({p.port for p in endpoint.ports if p.enabled and p.port > 0})
            if not enabled_ports:
                continue

            acls.append(
                {
                    "action": "accept",
                    "src": [cli_tag],
                    "dst": [f"{ct_tag}:{port}" for port in enabled_ports],
                }
            )

        return {
            "tagOwners": tag_owners,
            "acls": acls,
        }

    def sync_policy(self) -> dict[str, Any]:
        """Publica a política ACL atualizada no Headscale via `PUT /api/v1/policy`."""
        policy = self.build_policy()
        settings = get_settings()
        if not settings.headscale_url and isinstance(self.client, RestHeadscaleClient):
            logger.debug("[HEADSCALE_ACL] HEADSCALE_URL not configured; skipping remote policy push.")
            return {"synced": False, "rules": len(policy["acls"]), "policy": policy}

        policy_json = json.dumps(policy, indent=2)
        try:
            self.client.set_policy(policy_json)
            logger.info(
                "[HEADSCALE_ACL] Synced granular ACL policy to Headscale (%d tagOwners, %d rules).",
                len(policy["tagOwners"]),
                len(policy["acls"]),
            )
            return {"synced": True, "rules": len(policy["acls"]), "policy": policy}
        except Exception as exc:
            logger.warning("[HEADSCALE_ACL] Failed to push ACL policy to Headscale: %s", exc)
            return {"synced": False, "rules": len(policy["acls"]), "error": str(exc), "policy": policy}
