import logging
from datetime import datetime, timezone
from typing import Any

from arq import Retry

from app.db.database import SessionLocal
from app.integrations.headscale.exceptions import HeadscaleNotFoundError
from app.models.connection import Connection
from app.models.connection_status import ConnectionStatus
from app.repositories.headscale_node_repository import HeadscaleNodeRepository
from app.services.connection_cleanup_service import ConnectionCleanupService
from app.services.headscale.garbage_collector_service import HeadscaleGarbageCollectorService
from app.services.headscale.headscale_state_sync_service import HeadscaleStateSyncService
from app.services.headscale.node_service import HeadscaleNodeService
from app.services.headscale.user_service import HeadscaleUserService
from app.services.session_revocation_service import SessionRevocationService

logger = logging.getLogger(__name__)


def _backoff_seconds(ctx: dict[str, Any], base_seconds: int = 10, max_seconds: int = 300) -> int:
    job_try = int(ctx.get("job_try", 1))
    return min(max_seconds, base_seconds * (2 ** max(0, job_try - 1)))


async def cleanup_headscale_environment(
    ctx: dict[str, Any],
    environment_id: str,
    headscale_user_name: str,
) -> dict[str, str]:
    """
    Remove usuário e nós de um ambiente no Headscale de forma assíncrona, idempotente
    e com retry/backoff exponencial em falhas transitórias.
    """
    logger.info(
        "[WORKER] Cleaning up Headscale user '%s' for environment '%s' (attempt %s)",
        headscale_user_name,
        environment_id,
        ctx.get("job_try", 1),
    )
    try:
        with SessionLocal() as db:
            HeadscaleUserService(db).delete_user(headscale_user_name)
        logger.info("[WORKER] Headscale user '%s' removed successfully.", headscale_user_name)
        return {"status": "deleted", "user": headscale_user_name}
    except HeadscaleNotFoundError:
        logger.info("[WORKER] Headscale user '%s' already removed (idempotent).", headscale_user_name)
        return {"status": "already_removed", "user": headscale_user_name}
    except Exception as exc:
        defer = _backoff_seconds(ctx)
        logger.warning(
            "[WORKER] Failed to remove Headscale user '%s' (attempt %s): %s. Retrying in %ss.",
            headscale_user_name,
            ctx.get("job_try", 1),
            exc,
            defer,
        )
        raise Retry(defer=defer) from exc


async def expire_connection_job(
    ctx: dict[str, Any],
    connection_id: int,
) -> dict[str, Any]:
    """
    Delayed job agendado para o instante exato de `expires_at` de uma Connection.
    Marca conexões ainda PENDING como EXPIRED e remove eventual nó associado no Headscale.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    headscale_node_id: str | None = None

    with SessionLocal() as db:
        conn = db.get(Connection, connection_id)
        if conn is None:
            return {"status": "not_found", "connection_id": connection_id}

        if conn.status != ConnectionStatus.PENDING:
            return {"status": "skipped", "connection_id": connection_id, "current_status": str(conn.status)}

        if conn.expires_at is not None and conn.expires_at > now:
            return {"status": "not_expired_yet", "connection_id": connection_id}

        conn.status = ConnectionStatus.EXPIRED
        if conn.headscale_node_id:
            db_node = HeadscaleNodeRepository(db).get_by_id(conn.headscale_node_id)
            if db_node and db_node.headscale_node_id:
                headscale_node_id = db_node.headscale_node_id
        db.commit()

    if headscale_node_id:
        try:
            with SessionLocal() as db:
                HeadscaleNodeService(db).delete(headscale_node_id)
        except HeadscaleNotFoundError:
            logger.info("[WORKER] Headscale node '%s' already removed.", headscale_node_id)
        except Exception as exc:
            defer = _backoff_seconds(ctx)
            logger.warning(
                "[WORKER] Failed to delete expired Headscale node '%s': %s. Retrying in %ss.",
                headscale_node_id,
                exc,
                defer,
            )
            raise Retry(defer=defer) from exc

    logger.info("[WORKER] Connection '%s' expired at scheduled deadline.", connection_id)
    return {"status": "expired", "connection_id": connection_id}


async def revoke_token_sessions_job(
    ctx: dict[str, Any],
    access_token_id: int,
    reason: str = "token_expired",
) -> dict[str, Any]:
    """
    Delayed job (ou disparo explícito) para encerrar sessões PENDING/CONNECTED e remover
    o nó do cliente no Headscale no instante exato em que um AccessToken expira ou é revogado.
    """
    with SessionLocal() as db:
        from app.models.access_token import AccessToken

        token = db.get(AccessToken, access_token_id)
        if token is None:
            return {"status": "not_found", "access_token_id": access_token_id}

        now_utc = datetime.now(timezone.utc)
        if not SessionRevocationService._is_token_invalid(token, now_utc):
            return {"status": "still_valid", "access_token_id": access_token_id}

        return SessionRevocationService(db).revoke_sessions_for_access_token(
            access_token_id,
            reason=reason,
            commit=True,
        )


async def cleanup_expired_connections_cron(ctx: dict[str, Any]) -> int:
    """Cron de rede de segurança para expirar conexões PENDING órfãs e revogar sessões de tokens vencidos."""
    with SessionLocal() as db:
        count = ConnectionCleanupService(db).cleanup_expired_pending_connections()
        SessionRevocationService(db).revoke_expired_or_revoked_token_sessions()
    return count


async def sync_headscale_state_cron(ctx: dict[str, Any]) -> None:
    """Cron periódico de reconciliação de estado entre PostgreSQL e Headscale."""
    with SessionLocal() as db:
        await HeadscaleStateSyncService(db).sync()


async def garbage_collect_headscale_cron(ctx: dict[str, Any]) -> dict[str, int | bool]:
    """Cron periódico de garbage collection de usuários/nós órfãos e reconciliação de ACL no Headscale."""
    from app.services.headscale.policy_service import HeadscalePolicyService

    with SessionLocal() as db:
        summary = HeadscaleGarbageCollectorService(db).collect()
        acl_result = HeadscalePolicyService(db).sync_policy()
        summary["acl_synced"] = bool(acl_result.get("synced"))
        return summary
