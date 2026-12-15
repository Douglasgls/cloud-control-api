from datetime import datetime, timezone
from typing import Annotated, Optional

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.auth.blacklist import JWTBlacklistService
from app.auth.dependencies import optional_bearer_scheme
from app.auth.jwt import decode_access_token
from app.auth.schemas import AgentTokenPayload, TokenPayload
from app.core.rate_limit import client_rate_limit
from app.db.database import get_db
from app.dtos.network_catalog import NetworkCatalogResponseDTO
from app.repositories.environment_repository import EnvironmentRepository
from app.repositories.user_repository import UserRepository
from app.services.access_token_resolver import AccessTokenResolver
from app.services.network_catalog_service import NetworkCatalogService

router = APIRouter(prefix="/network", tags=["Network Discovery"])
DBSession = Annotated[Session, Depends(get_db)]


def _resolve_valid_access_token(db: Session, raw_token: str):
    """Valida um AccessToken de cliente (SHA-256) garantindo que está ativo e não expirado."""
    _, access_token = AccessTokenResolver(db).resolve(raw_token)
    if access_token is None or not access_token.active or access_token.revoked_at is not None:
        return None

    if access_token.expires_at is not None:
        exp = access_token.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            return None

    return access_token


@router.get(
    "/endpoints",
    response_model=NetworkCatalogResponseDTO,
    summary="Obter catálogo de endpoints de rede autorizados (.interno)",
    description=(
        "Exige autenticação via JWT (usuário ou agente) ou AccessToken do cliente "
        "(`X-Access-Token` ou `Authorization: Bearer`) e retorna somente os endpoints autorizados."
    ),
    dependencies=[Depends(client_rate_limit)],
)
def get_network_endpoints(
    db: DBSession,
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(optional_bearer_scheme)] = None,
    x_access_token: Annotated[Optional[str], Header(alias="X-Access-Token")] = None,
) -> NetworkCatalogResponseDTO:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Autenticação obrigatória para acessar o catálogo de endpoints.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    catalog_service = NetworkCatalogService(db)

    # 1. Autenticação via Authorization: Bearer (JWT de usuário, JWT de agente ou AccessToken)
    if credentials and credentials.credentials:
        raw = credentials.credentials.strip()
        try:
            decoded = decode_access_token(raw)
            token_type = decoded.get("type")

            if token_type == "user":
                payload = TokenPayload.model_validate(decoded)
                if JWTBlacklistService().is_revoked(payload.jti):
                    raise unauthorized
                user = UserRepository(db).get_by_id(int(payload.sub))
                if user is None:
                    raise unauthorized
                return catalog_service.get_catalog_for_user(user.id)

            if token_type == "agent":
                payload = AgentTokenPayload.model_validate(decoded)
                if payload.sub != "environment" or JWTBlacklistService().is_revoked(payload.jti):
                    raise unauthorized
                env = EnvironmentRepository(db).get_by_id(payload.environment_id)
                if env is None or env.user_id != payload.user_id:
                    raise unauthorized
                return catalog_service.get_catalog_for_environment(env.id)

            raise unauthorized
        except HTTPException:
            raise
        except (jwt.InvalidTokenError, ValueError):
            # Não é um JWT válido: tenta validar como AccessToken de cliente
            access_token = _resolve_valid_access_token(db, raw)
            if access_token is not None:
                return catalog_service.get_catalog_for_container(access_token.published_container_id)
            raise unauthorized

    # 2. Autenticação via header dedicado X-Access-Token (Cliente Desktop)
    if x_access_token and x_access_token.strip():
        access_token = _resolve_valid_access_token(db, x_access_token.strip())
        if access_token is not None:
            return catalog_service.get_catalog_for_container(access_token.published_container_id)
        raise unauthorized

    raise unauthorized
