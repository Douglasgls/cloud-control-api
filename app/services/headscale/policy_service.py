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


def build_container_tag_lookup(db: Session) -> dict[str, PublishedContainer]:
    """Mapeia `tag:ct-<id>` e `tag:client-<id>` para o PublishedContainer correspondente."""
    lookup: dict[str, PublishedContainer] = {}
    for ct in db.scalars(select(PublishedContainer)).all():
        lookup[container_acl_tag(ct.id)] = ct
        lookup[client_acl_tag(ct.id)] = ct
    return lookup


class HeadscalePolicyService:
    """
    Constrói e sincroniza políticas ACL de isolamento por container no Headscale
    usando `policy.mode: database` (`PUT /api/v1/policy`).

    Modelo de isolamento estrito por container (default-deny):
    - Cada container recebe a tag `tag:ct-<id>` e seus clientes autorizados `tag:client-<id>`.
    - A regra `accept` libera `tag:client-<id>` -> `tag:ct-<id>:*` (todas as portas do próprio
      container autorizado, permitindo adicionar proxies/portas no cliente sem bloqueio).
    - Comunicação lateral para qualquer outro container ou nó do mesmo ambiente é negada por padrão.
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
        """Monta o documento HuJSON/JSON de política ACL isolado por container."""
        containers = list(self.db.scalars(select(PublishedContainer)).all())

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

            acls.append(
                {
                    "action": "accept",
                    "src": [cli_tag],
                    "dst": [f"{ct_tag}:*"],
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

