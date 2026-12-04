import logging
from typing import Any

import redis

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_redis_client: Any | None = None
_redis_override: Any | None = None
_override_active: bool = False


def get_redis_client() -> Any | None:
    """Retorna cliente Redis compartilhado ou None quando REDIS_URL não está configurado."""
    global _redis_client

    if _override_active:
        return _redis_override

    if _redis_client is not None:
        return _redis_client

    settings = get_settings()
    if not settings.redis_url:
        return None

    _redis_client = redis.Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=settings.redis_socket_timeout,
        socket_timeout=settings.redis_socket_timeout,
    )
    return _redis_client


def set_redis_client_override(client: Any | None) -> None:
    """Sobrescreve o cliente Redis (uso em testes unitários/integração)."""
    global _redis_override, _override_active
    _redis_override = client
    _override_active = True


def reset_redis_client_override() -> None:
    """Remove a sobrescrita de teste do cliente Redis."""
    global _redis_override, _override_active
    _redis_override = None
    _override_active = False


def close_redis_client() -> None:
    """Fecha conexões abertas do pool Redis durante o shutdown da aplicação."""
    global _redis_client
    if _redis_client is not None:
        try:
            _redis_client.close()
        except Exception as exc:
            logger.warning("Failed to close Redis client cleanly: %s", exc)
        finally:
            _redis_client = None
