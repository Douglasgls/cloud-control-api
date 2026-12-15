from arq import cron

from app.core.config import get_settings
from app.worker.queue import parse_redis_settings
from app.worker.tasks import (
    cleanup_expired_connections_cron,
    cleanup_headscale_environment,
    expire_connection_job,
    garbage_collect_headscale_cron,
    revoke_token_sessions_job,
)


def _get_worker_redis_settings():
    settings = get_settings()
    redis_url = settings.redis_url or "redis://redis:6379/0"
    return parse_redis_settings(redis_url)


class WorkerSettings:
    """Configuração do worker assíncrono ARQ (`uv run arq app.worker.settings.WorkerSettings`)."""

    functions = [
        cleanup_headscale_environment,
        expire_connection_job,
        revoke_token_sessions_job,
    ]
    # Nota: HeadscaleStateSyncService roda exclusivamente na API (app/main.py) pois
    # precisa do connection_manager em memória para enviar eventos WebSocket aos agentes.
    cron_jobs = [
        cron(cleanup_expired_connections_cron, minute=set(range(0, 60, 3)), second=0),
        cron(garbage_collect_headscale_cron, minute={0, 15, 30, 45}, second=30),
    ]
    redis_settings = _get_worker_redis_settings()
    max_tries = get_settings().arq_max_tries
    job_timeout = get_settings().arq_job_timeout_seconds
    keep_result = 300
