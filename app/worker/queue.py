import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from arq.connections import RedisSettings, create_pool

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_enqueue_override: Callable[..., bool] | None = None


def parse_redis_settings(redis_url: str) -> RedisSettings:
    """Converte uma REDIS_URL padrão (redis:// ou rediss://) em arq.connections.RedisSettings."""
    parsed = urlparse(redis_url)
    host = parsed.hostname or "localhost"
    port = parsed.port or 6379
    database = int(parsed.path.lstrip("/") or 0)
    password = parsed.password
    ssl = parsed.scheme == "rediss"
    return RedisSettings(
        host=host,
        port=port,
        database=database,
        password=password,
        ssl=ssl,
    )


def set_enqueue_override(handler: Callable[..., bool] | None) -> None:
    """Permite interceptar enfileiramento de jobs em testes unitários/integração."""
    global _enqueue_override
    _enqueue_override = handler


def reset_enqueue_override() -> None:
    global _enqueue_override
    _enqueue_override = None


class TaskQueueService:
    """Cliente de enfileiramento assíncrono (ARQ + Redis) com fail-safe para fallback síncrono."""

    async def _enqueue_async(
        self,
        function_name: str,
        *args: Any,
        defer_by: timedelta | None = None,
        defer_until: datetime | None = None,
        job_id: str | None = None,
    ) -> bool:
        settings = get_settings()
        if not settings.arq_worker_enabled or not settings.redis_url:
            return False

        pool = None
        try:
            redis_settings = parse_redis_settings(settings.redis_url)
            pool = await create_pool(redis_settings)
            await pool.enqueue_job(
                function_name,
                *args,
                _job_id=job_id,
                _defer_by=defer_by,
                _defer_until=defer_until,
            )
            return True
        except Exception as exc:
            logger.warning(
                "Failed to enqueue ARQ job '%s' (job_id=%s): %s",
                function_name,
                job_id,
                exc,
            )
            return False
        finally:
            if pool is not None:
                try:
                    await pool.aclose()
                except Exception:
                    try:
                        await pool.close()
                    except Exception:
                        pass

    def enqueue_sync(
        self,
        function_name: str,
        *args: Any,
        defer_by: timedelta | None = None,
        defer_until: datetime | None = None,
        job_id: str | None = None,
    ) -> bool:
        """
        Enfileira um job ARQ a partir de código síncrono (ex.: endpoints FastAPI def).
        Retorna True se enfileirado com sucesso; False se desabilitado ou indisponível.
        """
        if _enqueue_override is not None:
            return bool(
                _enqueue_override(
                    function_name,
                    *args,
                    defer_by=defer_by,
                    defer_until=defer_until,
                    job_id=job_id,
                )
            )

        settings = get_settings()
        if not settings.arq_worker_enabled or not settings.redis_url:
            return False

        if defer_until is not None and defer_until.tzinfo is None:
            defer_until = defer_until.replace(tzinfo=timezone.utc)

        try:
            return asyncio.run(
                self._enqueue_async(
                    function_name,
                    *args,
                    defer_by=defer_by,
                    defer_until=defer_until,
                    job_id=job_id,
                )
            )
        except RuntimeError:
            # Caso já exista um event loop ativo na thread corrente, cai no fallback seguro
            logger.warning(
                "Active event loop detected during sync enqueue of '%s'; falling back.",
                function_name,
            )
            return False
