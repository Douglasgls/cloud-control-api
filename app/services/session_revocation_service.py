import logging
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.integrations.headscale.exceptions import HeadscaleNotFoundError
from app.models.access_token import AccessToken
from app.models.connection import Connection
from app.models.connection_status import ConnectionStatus
from app.models.headscale_preauth_key import HeadscalePreAuthKey
from app.repositories.headscale_node_repository import HeadscaleNodeRepository
from app.services.headscale.node_service import HeadscaleNodeService
from app.services.headscale.preauthkey_service import HeadscalePreAuthKeyService

logger = logging.getLogger(__name__)


class SessionRevocationService:
    """
    Revoga efetivamente sessões ativas (PENDING e CONNECTED) quando um AccessToken
    é revogado, removido ou expira:
    - Transiciona Connection -> REVOKED (registrando disconnected_at).
    - Remove o nó do cliente diretamente no Headscale (cortando a conectividade WireGuard).
    - Expira eventuais PreAuthKeys não usadas vinculadas à conexão.
    """

    def __init__(
        self,
        db: Session,
        node_service: Optional[HeadscaleNodeService] = None,
        preauthkey_service: Optional[HeadscalePreAuthKeyService] = None,
    ) -> None:
        self.db = db
        self.node_repo = HeadscaleNodeRepository(db)
        self._node_service = node_service
        self._preauthkey_service = preauthkey_service

    @property
    def node_service(self) -> HeadscaleNodeService:
        if self._node_service is None:
            self._node_service = HeadscaleNodeService(self.db)
        return self._node_service

    @property
    def preauthkey_service(self) -> HeadscalePreAuthKeyService:
        if self._preauthkey_service is None:
            self._preauthkey_service = HeadscalePreAuthKeyService(self.db)
        return self._preauthkey_service

    @staticmethod
    def _is_token_invalid(token: AccessToken, now_utc: datetime) -> bool:
        if not token.active or token.revoked_at is not None:
            return True
        if token.expires_at is not None:
            exp = token.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= now_utc:
                return True
        return False

    def _delete_headscale_node_safe(self, headscale_node_id: str) -> bool:
        try:
            self.node_service.delete(headscale_node_id)
            return True
        except HeadscaleNotFoundError:
            logger.info("[SESSION_REVOCATION] Headscale node '%s' already removed.", headscale_node_id)
            return True
        except Exception as exc:
            logger.warning(
                "[SESSION_REVOCATION] Failed to delete Headscale node '%s': %s",
                headscale_node_id,
                exc,
            )
            return False

    def _expire_preauth_key_safe(self, key: HeadscalePreAuthKey) -> None:
        if key.used or not key.headscale_user:
            return
        try:
            self.preauthkey_service.expire(key.headscale_user.name, key.key_name)
        except Exception as exc:
            logger.warning(
                "[SESSION_REVOCATION] Failed to expire PreAuthKey '%s': %s",
                key.id,
                exc,
            )

    def revoke_sessions_for_access_token(
        self,
        access_token_id: int,
        *,
        reason: str = "token_revoked",
        commit: bool = True,
    ) -> dict[str, Any]:
        """Encerra todas as conexões PENDING/CONNECTED de um AccessToken e remove seus nós no Headscale."""
        stmt = select(Connection).where(
            Connection.access_token_id == access_token_id,
            Connection.status.in_([ConnectionStatus.PENDING, ConnectionStatus.CONNECTED]),
        )
        active_connections = list(self.db.scalars(stmt).all())

        if not active_connections:
            return {
                "access_token_id": access_token_id,
                "connections_revoked": 0,
                "headscale_nodes_deleted": 0,
                "reason": reason,
            }

        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        revoked_count = 0
        deleted_nodes = 0
        deleted_hs_ids: set[str] = set()

        for conn in active_connections:
            conn.status = ConnectionStatus.REVOKED
            conn.disconnected_at = now_naive
            revoked_count += 1

            # Expira preauth key caso ainda não tenha sido usada
            if conn.headscale_preauth_key_id:
                db_key = self.db.get(HeadscalePreAuthKey, conn.headscale_preauth_key_id)
                if db_key is not None and not db_key.used:
                    self._expire_preauth_key_safe(db_key)

            # Remove o nó do cliente no Headscale (corta conectividade WireGuard)
            if conn.headscale_node_id:
                db_node = self.node_repo.get_by_id(conn.headscale_node_id)
                if db_node and db_node.headscale_node_id and db_node.headscale_node_id not in deleted_hs_ids:
                    if self._delete_headscale_node_safe(db_node.headscale_node_id):
                        deleted_hs_ids.add(db_node.headscale_node_id)
                        deleted_nodes += 1
                    # Remove registro do nó no banco (mantendo histórico da Connection com FK SET NULL)
                    conn.headscale_node_id = None
                    self.node_repo.delete(db_node)

        if commit:
            self.db.commit()
        else:
            self.db.flush()

        logger.info(
            "[SESSION_REVOCATION] Token %s (%s): revoked=%d connection(s), deleted=%d Headscale node(s).",
            access_token_id,
            reason,
            revoked_count,
            deleted_nodes,
        )
        return {
            "access_token_id": access_token_id,
            "connections_revoked": revoked_count,
            "headscale_nodes_deleted": deleted_nodes,
            "reason": reason,
        }

    def revoke_expired_or_revoked_token_sessions(self) -> dict[str, int]:
        """
        Varredura de segurança: encontra quaisquer conexões PENDING/CONNECTED cujos
        AccessTokens já estejam revogados ou expirados e encerra todas.
        """
        now_utc = datetime.now(timezone.utc)
        stmt = (
            select(AccessToken)
            .join(Connection, Connection.access_token_id == AccessToken.id)
            .where(Connection.status.in_([ConnectionStatus.PENDING, ConnectionStatus.CONNECTED]))
            .distinct()
        )
        tokens_with_active_sessions = list(self.db.scalars(stmt).all())

        total_connections = 0
        total_nodes = 0
        tokens_processed = 0

        for token in tokens_with_active_sessions:
            if not self._is_token_invalid(token, now_utc):
                continue
            reason = "token_revoked" if (not token.active or token.revoked_at is not None) else "token_expired"
            res = self.revoke_sessions_for_access_token(token.id, reason=reason, commit=True)
            total_connections += int(res["connections_revoked"])
            total_nodes += int(res["headscale_nodes_deleted"])
            if res["connections_revoked"] > 0:
                tokens_processed += 1

        return {
            "tokens_processed": tokens_processed,
            "connections_revoked": total_connections,
            "headscale_nodes_deleted": total_nodes,
        }
