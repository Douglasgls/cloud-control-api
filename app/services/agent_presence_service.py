import logging
from datetime import datetime, timezone
from typing import Any

from app.core.config import get_settings
from app.core.redis import get_redis_client

logger = logging.getLogger(__name__)

AGENT_PRESENCE_PREFIX = "agent:online:"


class AgentPresenceService:
    """Mantém presença e heartbeat de agentes no Redis com TTL para aliviar escritas no PostgreSQL."""

    def __init__(self, redis_client: Any | None = None) -> None:
        self._redis = redis_client if redis_client is not None else get_redis_client()

    @staticmethod
    def _key(environment_id: str) -> str:
        return f"{AGENT_PRESENCE_PREFIX}{environment_id}"

    def mark_online(
        self,
        environment_id: str,
        last_ping: datetime | None = None,
        ttl_seconds: int | None = None,
    ) -> bool:
        """Grava/renova presença do agente no Redis com TTL. Retorna False se Redis indisponível."""
        if self._redis is None:
            return False

        timestamp = (last_ping or datetime.now(timezone.utc)).isoformat()
        ttl = ttl_seconds if ttl_seconds is not None else get_settings().redis_heartbeat_ttl_seconds
        try:
            self._redis.setex(self._key(environment_id), max(1, int(ttl)), timestamp)
            return True
        except Exception as exc:
            logger.warning(
                "Redis unavailable while updating presence for environment=%s: %s",
                environment_id,
                exc,
            )
            return False

    def mark_offline(self, environment_id: str) -> bool:
        """Remove a chave de presença do agente ao desconectar."""
        if self._redis is None:
            return False

        try:
            self._redis.delete(self._key(environment_id))
            return True
        except Exception as exc:
            logger.warning(
                "Redis unavailable while clearing presence for environment=%s: %s",
                environment_id,
                exc,
            )
            return False

    def is_online(self, environment_id: str) -> bool | None:
        """Retorna True/False consultando o Redis, ou None quando Redis não está disponível."""
        if self._redis is None:
            return None

        try:
            return bool(self._redis.exists(self._key(environment_id)))
        except Exception as exc:
            logger.warning(
                "Redis unavailable while checking presence for environment=%s: %s",
                environment_id,
                exc,
            )
            return None

    def get_last_heartbeat(self, environment_id: str) -> datetime | None:
        """Retorna o timestamp do último heartbeat armazenado no Redis, se existir."""
        if self._redis is None:
            return None

        try:
            raw = self._redis.get(self._key(environment_id))
            if not raw:
                return None
            return datetime.fromisoformat(raw)
        except Exception as exc:
            logger.warning(
                "Redis unavailable while reading heartbeat for environment=%s: %s",
                environment_id,
                exc,
            )
            return None
