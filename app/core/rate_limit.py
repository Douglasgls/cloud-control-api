import logging
from typing import Any, Callable

from fastapi import HTTPException, Request, status

from app.core.config import get_settings
from app.core.redis import get_redis_client

logger = logging.getLogger(__name__)

RATE_LIMIT_PREFIX = "ratelimit:"


def _extract_client_ip(request: Request) -> str:
    """
    Extrai o IP real do cliente priorizando `X-Real-IP` (sobrescrito pelo proxy reverso Caddy
    com `{remote_host}`) e fazendo fallback para `request.client.host`.
    Não confia no primeiro elemento de `X-Forwarded-For`, pois clientes podem injetá-lo para
    contornar o rate limiting.
    """
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        cleaned = real_ip.strip()
        if cleaned:
            return cleaned
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class RateLimiter:
    """Rate limiter distribuído baseado em contadores atômicos (INCR + EXPIRE) no Redis."""

    def __init__(self, redis_client: Any | None = None) -> None:
        self._redis = redis_client if redis_client is not None else get_redis_client()

    def check(self, scope: str, identifier: str, max_requests: int, window_seconds: int) -> tuple[bool, int]:
        """
        Incrementa contador e retorna (allowed, retry_after_seconds).
        Opera em modo fail-open caso o Redis não esteja configurado ou indisponível.
        """
        if self._redis is None or max_requests <= 0 or window_seconds <= 0:
            return True, 0

        key = f"{RATE_LIMIT_PREFIX}{scope}:{identifier}"
        try:
            current = int(self._redis.incr(key))
            if current == 1:
                self._redis.expire(key, window_seconds)
                ttl = window_seconds
            else:
                ttl = int(self._redis.ttl(key))
                if ttl < 0:
                    self._redis.expire(key, window_seconds)
                    ttl = window_seconds

            if current > max_requests:
                return False, max(1, ttl)
            return True, max(0, ttl)
        except Exception as exc:
            logger.warning("Redis unavailable during rate limit check (scope=%s): %s", scope, exc)
            return True, 0


def rate_limit_dependency(
    scope: str,
    *,
    max_requests_attr: str,
    window_seconds_attr: str,
) -> Callable[[Request], None]:
    """Cria dependência FastAPI de rate limiting parametrizada pelas Settings."""

    def _dependency(request: Request) -> None:
        settings = get_settings()
        if not settings.rate_limit_enabled:
            return

        max_requests = int(getattr(settings, max_requests_attr))
        window_seconds = int(getattr(settings, window_seconds_attr))
        client_ip = _extract_client_ip(request)

        allowed, retry_after = RateLimiter().check(
            scope=scope,
            identifier=client_ip,
            max_requests=max_requests,
            window_seconds=window_seconds,
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Muitas requisições. Tente novamente em instantes.",
                headers={"Retry-After": str(retry_after)},
            )

    return _dependency


auth_rate_limit = rate_limit_dependency(
    "auth",
    max_requests_attr="rate_limit_auth_max_requests",
    window_seconds_attr="rate_limit_auth_window_seconds",
)

client_rate_limit = rate_limit_dependency(
    "client",
    max_requests_attr="rate_limit_client_max_requests",
    window_seconds_attr="rate_limit_client_window_seconds",
)
