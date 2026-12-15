from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt

from app.core.config import get_settings


def create_access_token(*, subject: str) -> str:
    settings = get_settings()
    expires_at = datetime.now(timezone.utc) + timedelta(
        minutes=settings.jwt_access_token_expire_minutes
    )
    return jwt.encode(
        {"sub": subject, "exp": expires_at, "type": "user", "jti": str(uuid4())},
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )


def create_refresh_token(*, subject: str) -> str:
    """Emite um JWT de refresh de longa duração para renovação de sessão do usuário."""
    settings = get_settings()
    expires_at = datetime.now(timezone.utc) + timedelta(
        days=settings.jwt_refresh_token_expire_days
    )
    return jwt.encode(
        {"sub": subject, "exp": expires_at, "type": "refresh", "jti": str(uuid4())},
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )


def create_agent_access_token(*, environment_id: str, user_id: int) -> str:
    """Emite um JWT exclusivo para chamadas autenticadas da API Local."""
    settings = get_settings()
    expires_at = datetime.now(timezone.utc) + timedelta(
        minutes=settings.jwt_agent_token_expire_minutes
    )
    return jwt.encode(
        {
            "sub": "environment",
            "environment_id": environment_id,
            "user_id": user_id,
            "exp": expires_at,
            "type": "agent",
            "jti": str(uuid4()),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )


def decode_access_token(token: str) -> dict[str, object]:
    settings = get_settings()
    return jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])


def decode_refresh_token(token: str) -> dict[str, object]:
    payload = decode_access_token(token)
    if payload.get("type") != "refresh":
        raise jwt.InvalidTokenError("Token informado não é um refresh token.")
    return payload
