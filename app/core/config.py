from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configurações carregadas por variáveis de ambiente ou arquivo .env."""

    database_url: str
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 30
    jwt_refresh_token_expire_days: int = 7
    jwt_agent_token_expire_minutes: int = 1440

    # Headscale Integration Settings
    headscale_url: str = ""
    headscale_public_url: str = ""
    headscale_api_key: str = ""
    headscale_timeout: int = 10
    headscale_sync_interval: int = 30
    headscale_gc_grace_minutes: int = 10

    # Redis & Cache Settings (Rate Limit, JWT Blacklist, Agent Presence)
    redis_url: str = ""
    redis_socket_timeout: float = 2.0
    redis_heartbeat_ttl_seconds: int = 90

    # ARQ Async Worker Settings
    arq_worker_enabled: bool = True
    arq_max_tries: int = 5
    arq_job_timeout_seconds: int = 60

    # Rate Limiting Settings
    rate_limit_enabled: bool = True
    rate_limit_auth_max_requests: int = 10
    rate_limit_auth_window_seconds: int = 60
    rate_limit_client_max_requests: int = 30
    rate_limit_client_window_seconds: int = 60

    @field_validator("headscale_url", "headscale_public_url", mode="before")
    @classmethod
    def format_headscale_url(cls, v: str) -> str:
        if not v:
            return ""
        url = v.strip().rstrip("/")
        if url and not (url.startswith("http://") or url.startswith("https://")):
            url = f"http://{url}"
        return url

    @property
    def effective_headscale_public_url(self) -> str:
        return self.headscale_public_url or self.headscale_url

    @property
    def jwt_access_token_expires_in(self) -> int:
        return self.jwt_access_token_expire_minutes * 60

    @property
    def jwt_agent_token_expires_in(self) -> int:
        return self.jwt_agent_token_expire_minutes * 60

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
