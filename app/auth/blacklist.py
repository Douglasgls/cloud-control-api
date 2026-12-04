import logging
from datetime import datetime, timezone
from typing import Any

from app.core.redis import get_redis_client

logger = logging.getLogger(__name__)

JWT_BLACKLIST_PREFIX = "jwt:blacklist:"


class JWTBlacklistService:
    """Gerencia revogação imediata de JWTs via jti com TTL no Redis."""

    def __init__(self, redis_client: Any | None = None) -> None:
        self._redis = redis_client if redis_client is not None else get_redis_client()

    @staticmethod
    def _key(jti: str) -> str:
        return f"{JWT_BLACKLIST_PREFIX}{jti}"

    def revoke_token(self, jti: str | None, exp: int | float | datetime | None) -> bool:
        """Adiciona o jti à blacklist com TTL igual ao tempo restante de validade do token."""
        if not jti or self._redis is None:
            return False

        now_ts = datetime.now(timezone.utc).timestamp()
        if isinstance(exp, datetime):
            exp_ts = exp.timestamp()
        elif isinstance(exp, (int, float)):
            exp_ts = float(exp)
        else:
            return False

        remaining_seconds = int(exp_ts - now_ts)
        if remaining_seconds <= 0:
            return False

        try:
            self._redis.setex(self._key(jti), remaining_seconds, "1")
            return True
        except Exception as exc:
            logger.warning("Redis unavailable while revoking JWT jti=%s: %s", jti, exc)
            return False

    def is_revoked(self, jti: str | None) -> bool:
        """Verifica se o jti consta na blacklist do Redis (fail-open se Redis indisponível)."""
        if not jti or self._redis is None:
            return False

        try:
            return bool(self._redis.exists(self._key(jti)))
        except Exception as exc:
            logger.warning("Redis unavailable while checking JWT blacklist jti=%s: %s", jti, exc)
            return False
