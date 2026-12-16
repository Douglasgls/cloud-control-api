import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.integrations.headscale import IHeadscaleClient, RestHeadscaleClient
from app.integrations.headscale.exceptions import (
    HeadscaleConnectionError,
    HeadscaleError,
    HeadscaleNotFoundError,
)
from app.integrations.headscale.mapper import extract_node_tags, parse_datetime
from app.models.connection import Connection
from app.models.connection_status import ConnectionStatus
from app.models.environment import Environment
from app.models.headscale_node import HeadscaleNode
from app.models.headscale_user import HeadscaleUser
from app.models.published_container import PublishedContainer
from app.models.published_node import PublishedNode

logger = logging.getLogger(__name__)


class HeadscaleGarbageCollectorService:
    """
    Garbage collector periódico para remover lixo órfão tanto no Headscale quanto no PostgreSQL:
    1. Usuários `env_<uuid>` e seus nós no Headscale cujo Environment já foi removido do banco.
    2. Nós offline órfãos no Headscale (de containers apagados ou clientes expirados/órfãos)
       que não estão ligados a nenhum PublishedContainer nem a nenhuma Connection ativa,
       respeitando uma janela de carência configurável (`grace_minutes`).
    3. Registros fantasma em `headscale_nodes` no PostgreSQL que não existem mais no Headscale.
    """

    def __init__(
        self,
        db: Session,
        client: Optional[IHeadscaleClient] = None,
        grace_minutes: Optional[int] = None,
    ) -> None:
        self.db = db
        settings = get_settings()
        self.grace_minutes = (
            grace_minutes if grace_minutes is not None else settings.headscale_gc_grace_minutes
        )
        if client is not None:
            self.client = client
        else:
            self.client = RestHeadscaleClient(
                base_url=settings.headscale_url,
                api_key=settings.headscale_api_key,
                timeout=float(settings.headscale_timeout),
            )

    @staticmethod
    def _is_past_grace_period(api_node: Any, now_utc: datetime, grace_delta: timedelta) -> bool:
        expiry = parse_datetime(getattr(api_node, "expiry", None))
        if expiry is not None and expiry <= now_utc:
            return True

        last_seen = parse_datetime(
            getattr(api_node, "lastSeen", None) or getattr(api_node, "last_seen", None)
        )
        if last_seen is None:
            return True
        return (now_utc - last_seen) >= grace_delta

    def _safe_delete_headscale_node(self, headscale_node_id: str) -> bool:
        try:
            self.client.delete_node(str(headscale_node_id))
            return True
        except HeadscaleNotFoundError:
            return True
        except Exception as exc:
            logger.warning("[HEADSCALE_GC] Failed to delete Headscale node '%s': %s", headscale_node_id, exc)
            return False

    def _safe_delete_headscale_user(self, user_name: str) -> bool:
        try:
            self.client.delete_user(user_name)
            return True
        except HeadscaleNotFoundError:
            return True
        except Exception as exc:
            logger.warning("[HEADSCALE_GC] Failed to delete Headscale user '%s': %s", user_name, exc)
            return False

    def collect(self) -> dict[str, int | bool]:
        summary: dict[str, int | bool] = {
            "orphan_users_deleted": 0,
            "orphan_env_nodes_deleted": 0,
            "orphan_headscale_nodes_deleted": 0,
            "stale_db_nodes_deleted": 0,
            "error": False,
        }

        try:
            api_users = self.client.list_users().users
            api_nodes = self.client.list_nodes(user=None).nodes
        except (HeadscaleConnectionError, HeadscaleError, Exception) as exc:
            logger.warning("[HEADSCALE_GC] Headscale unavailable, skipping GC cycle: %s", exc)
            summary["error"] = True
            return summary

        now_utc = datetime.now(timezone.utc)
        grace_delta = timedelta(minutes=max(0, self.grace_minutes))

        # Carrega IDs existentes no banco de dados (fonte de verdade)
        existing_env_ids = set(self.db.scalars(select(Environment.id)).all())
        existing_container_ids = set(self.db.scalars(select(PublishedContainer.id)).all())

        # Identidades de nós pertencentes a containers ainda ativos (PublishedNode)
        active_published_nodes = list(self.db.scalars(select(PublishedNode)).all())
        active_machine_keys: set[str] = set()
        active_node_keys: set[str] = set()
        active_ips: set[str] = set()
        for pn in active_published_nodes:
            if pn.published_container_id not in existing_container_ids:
                continue
            if pn.machine_id:
                active_machine_keys.add(pn.machine_id)
            if pn.node_key:
                active_node_keys.add(pn.node_key)
            if pn.tailscale_ip:
                active_ips.add(pn.tailscale_ip.split()[0].strip())

        # HeadscaleNode IDs (DB) ligados a conexões ativas (PENDING ou CONNECTED)
        active_conn_node_db_ids = set(
            self.db.scalars(
                select(Connection.headscale_node_id).where(
                    Connection.headscale_node_id.isnot(None),
                    Connection.status.in_([ConnectionStatus.PENDING, ConnectionStatus.CONNECTED]),
                )
            ).all()
        )

        db_nodes = list(self.db.scalars(select(HeadscaleNode)).all())
        db_nodes_by_hs_id = {str(n.headscale_node_id): n for n in db_nodes}

        # ----------------------------------------------------------------------
        # 1. Ambientes apagados: usuários `env_<uuid>` órfãos no Headscale
        # ----------------------------------------------------------------------
        orphan_user_names: set[str] = set()
        for u in api_users:
            if not u.name.startswith("env_"):
                continue
            env_id = u.name.removeprefix("env_")
            if env_id not in existing_env_ids:
                orphan_user_names.add(u.name)

        deleted_api_node_ids: set[str] = set()

        for api_node in api_nodes:
            user_name = api_node.user.name if api_node.user else ""
            if user_name in orphan_user_names:
                node_id_str = str(api_node.id)
                if self._safe_delete_headscale_node(node_id_str):
                    deleted_api_node_ids.add(node_id_str)
                    summary["orphan_env_nodes_deleted"] = int(summary["orphan_env_nodes_deleted"]) + 1
                    db_node = db_nodes_by_hs_id.pop(node_id_str, None)
                    if db_node is not None:
                        self.db.delete(db_node)

        for orphan_user in orphan_user_names:
            if self._safe_delete_headscale_user(orphan_user):
                summary["orphan_users_deleted"] = int(summary["orphan_users_deleted"]) + 1
                stale_db_user = self.db.scalar(
                    select(HeadscaleUser).where(HeadscaleUser.name == orphan_user)
                )
                if stale_db_user is not None:
                    self.db.delete(stale_db_user)

        # ----------------------------------------------------------------------
        # 2. Nós offline órfãos em ambientes existentes (containers/clientes apagados)
        # ----------------------------------------------------------------------
        surviving_api_node_ids: set[str] = set()
        for api_node in api_nodes:
            node_id_str = str(api_node.id)
            if node_id_str in deleted_api_node_ids:
                continue

            user_name = api_node.user.name if api_node.user else ""
            node_tags = extract_node_tags(api_node)
            is_managed_tagged_node = any(
                t.startswith("tag:ct-") or t.startswith("tag:client-")
                for t in node_tags
            )
            if not user_name.startswith("env_") and not is_managed_tagged_node:
                surviving_api_node_ids.add(node_id_str)
                continue

            # Nunca remove nós online de ambientes existentes
            if bool(getattr(api_node, "online", False)):
                surviving_api_node_ids.add(node_id_str)
                continue

            db_node = db_nodes_by_hs_id.get(node_id_str)
            mkey = getattr(api_node, "machineKey", None) or getattr(api_node, "machine_key", None)
            nkey = getattr(api_node, "nodeKey", None) or getattr(api_node, "node_key", None)
            ips = getattr(api_node, "ipAddresses", None) or getattr(api_node, "ip_addresses", []) or []

            linked_to_active_container = (
                (db_node is not None and db_node.published_container_id in existing_container_ids)
                or (bool(mkey) and mkey in active_machine_keys)
                or (bool(nkey) and nkey in active_node_keys)
                or any(ip in active_ips for ip in ips)
            )
            linked_to_active_connection = (
                db_node is not None and db_node.id in active_conn_node_db_ids
            )

            if (
                not linked_to_active_container
                and not linked_to_active_connection
                and self._is_past_grace_period(api_node, now_utc, grace_delta)
            ):
                if self._safe_delete_headscale_node(node_id_str):
                    deleted_api_node_ids.add(node_id_str)
                    summary["orphan_headscale_nodes_deleted"] = (
                        int(summary["orphan_headscale_nodes_deleted"]) + 1
                    )
                    if db_node is not None:
                        self.db.delete(db_node)
                        db_nodes_by_hs_id.pop(node_id_str, None)
                    continue

            surviving_api_node_ids.add(node_id_str)

        # ----------------------------------------------------------------------
        # 3. Registros fantasma em `headscale_nodes` no DB que não existem mais no Headscale
        # ----------------------------------------------------------------------
        for hs_id, db_node in list(db_nodes_by_hs_id.items()):
            if hs_id not in surviving_api_node_ids and db_node.id not in active_conn_node_db_ids:
                self.db.delete(db_node)
                summary["stale_db_nodes_deleted"] = int(summary["stale_db_nodes_deleted"]) + 1

        self.db.commit()
        logger.info("[HEADSCALE_GC] Completed garbage collection: %s", summary)
        return summary
