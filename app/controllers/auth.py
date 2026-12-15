from typing import Annotated

import jwt
from fastapi import APIRouter, Body, Depends, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.auth.blacklist import JWTBlacklistService
from app.auth.dependencies import bearer_scheme, get_current_user
from app.auth.jwt import decode_access_token, decode_refresh_token
from app.core.rate_limit import auth_rate_limit
from app.db.database import get_db
from app.dtos.auth import (
    LoginDTO,
    LoginResponseDTO,
    LogoutRequestDTO,
    RefreshTokenRequestDTO,
    RegisterDTO,
    UserResponseDTO,
)
from app.models.user import User
from app.services.authentication_service import AuthenticationService
from app.services.user_service import UserService

router = APIRouter(prefix="/auth", tags=["Authentication"])
DBSession = Annotated[Session, Depends(get_db)]


@router.post(
    "/register",
    response_model=UserResponseDTO,
    status_code=status.HTTP_201_CREATED,
    summary="Cadastrar usuário",
    dependencies=[Depends(auth_rate_limit)],
)
def register(data: RegisterDTO, db: DBSession) -> UserResponseDTO:
    return UserResponseDTO.model_validate(UserService(db).register(data))


@router.post(
    "/login",
    response_model=LoginResponseDTO,
    summary="Autenticar usuário",
    dependencies=[Depends(auth_rate_limit)],
)
def login(data: LoginDTO, db: DBSession) -> LoginResponseDTO:
    return AuthenticationService(db).login(data)


@router.post(
    "/refresh",
    response_model=LoginResponseDTO,
    summary="Renovar access token usando refresh token (com rotação)",
    dependencies=[Depends(auth_rate_limit)],
)
def refresh_token(data: RefreshTokenRequestDTO, db: DBSession) -> LoginResponseDTO:
    return AuthenticationService(db).refresh(data.refresh_token)


@router.post(
    "/logout",
    status_code=status.HTTP_200_OK,
    summary="Encerrar sessão e revogar access token (e refresh token opcional)",
)
def logout(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer_scheme)],
    _: Annotated[User, Depends(get_current_user)],
    data: Annotated[LogoutRequestDTO | None, Body()] = None,
) -> dict[str, str]:
    blacklist = JWTBlacklistService()
    payload = decode_access_token(credentials.credentials)
    blacklist.revoke_token(payload.get("jti"), payload.get("exp"))

    if data and data.refresh_token:
        try:
            refresh_payload = decode_refresh_token(data.refresh_token)
            blacklist.revoke_token(refresh_payload.get("jti"), refresh_payload.get("exp"))
        except jwt.InvalidTokenError:
            pass

    return {"message": "Logout realizado com sucesso."}
