import jwt
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.auth.blacklist import JWTBlacklistService
from app.auth.jwt import create_access_token, create_refresh_token, decode_refresh_token
from app.auth.password import verify_password
from app.core.config import get_settings
from app.dtos.auth import LoginDTO, LoginResponseDTO, UserResponseDTO
from app.repositories.user_repository import UserRepository


class AuthenticationService:
    def __init__(self, db: Session) -> None:
        self.users = UserRepository(db)

    def _build_login_response(self, user) -> LoginResponseDTO:
        settings = get_settings()
        return LoginResponseDTO(
            access_token=create_access_token(subject=str(user.id)),
            refresh_token=create_refresh_token(subject=str(user.id)),
            expires_in=settings.jwt_access_token_expires_in,
            user=UserResponseDTO.model_validate(user),
        )

    def login(self, data: LoginDTO) -> LoginResponseDTO:
        user = self.users.get_by_email(str(data.email).lower())
        if user is None or not verify_password(data.password, user.password_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="E-mail ou senha inválidos.",
            )
        return self._build_login_response(user)

    def refresh(self, refresh_token: str) -> LoginResponseDTO:
        unauthorized = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token inválido, expirado ou revogado.",
            headers={"WWW-Authenticate": "Bearer"},
        )
        blacklist = JWTBlacklistService()
        try:
            payload = decode_refresh_token(refresh_token)
            jti = payload.get("jti")
            if blacklist.is_revoked(str(jti) if jti else None):
                raise ValueError("Refresh token revogado")
            user_id = int(str(payload.get("sub")))
        except (jwt.InvalidTokenError, ValueError, TypeError):
            raise unauthorized

        user = self.users.get_by_id(user_id)
        if user is None:
            raise unauthorized

        # Rotação de refresh token: revoga o refresh anterior antes de emitir o novo par.
        blacklist.revoke_token(
            str(payload.get("jti")) if payload.get("jti") else None,
            payload.get("exp"),
        )
        return self._build_login_response(user)
