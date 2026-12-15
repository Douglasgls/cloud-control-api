import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.dtos.client_connection import (
    ClientConnectionConfirmRequestDTO,
    ClientConnectionConfirmResponseDTO,
    ValidationCode,
)
from app.models.connection_status import ConnectionStatus
from app.repositories.connection_repository import ConnectionRepository
from app.services.access_token_resolver import AccessTokenResolver

logger = logging.getLogger(__name__)


class ClientConnectionConfirmService:
    """Service responsible solely for confirming a client connection handshake after tailscale up."""

    def __init__(
        self,
        db: Session,
        connection_repo: Optional[ConnectionRepository] = None,
        token_resolver: Optional[AccessTokenResolver] = None,
    ) -> None:
        self.db = db
        self.connection_repo = connection_repo or ConnectionRepository(db)
        self.token_resolver = token_resolver or AccessTokenResolver(db)

    def confirm(
        self, request: ClientConnectionConfirmRequestDTO
    ) -> ClientConnectionConfirmResponseDTO:
        logger.info(f"Processing client connection confirmation handshake for Public Connection ID: {request.connection_id}")

        _, access_token = self.token_resolver.resolve(request.access_token)
        if access_token is None:
            logger.warning("Connection confirmation failed: access token not found.")
            return ClientConnectionConfirmResponseDTO(
                success=False,
                connection_id=request.connection_id,
                status="UNAUTHORIZED",
                code=ValidationCode.TOKEN_NOT_FOUND,
                message="Invalid access token.",
            )

        if not access_token.active or access_token.revoked_at is not None:
            logger.warning("Connection confirmation failed: access token %s is revoked.", access_token.id)
            return ClientConnectionConfirmResponseDTO(
                success=False,
                connection_id=request.connection_id,
                status="UNAUTHORIZED",
                code=ValidationCode.TOKEN_REVOKED,
                message="Access token has been revoked.",
            )

        now = datetime.now(timezone.utc)
        if access_token.expires_at is not None:
            tok_exp = (
                access_token.expires_at
                if access_token.expires_at.tzinfo is not None
                else access_token.expires_at.replace(tzinfo=timezone.utc)
            )
            if tok_exp <= now:
                logger.warning("Connection confirmation failed: access token %s has expired.", access_token.id)
                return ClientConnectionConfirmResponseDTO(
                    success=False,
                    connection_id=request.connection_id,
                    status="UNAUTHORIZED",
                    code=ValidationCode.TOKEN_EXPIRED,
                    message="Access token has expired.",
                )

        connection = self.connection_repo.get_by_public_id(request.connection_id)
        if not connection:
            logger.warning(f"Connection confirmation failed: Connection public_id '{request.connection_id}' not found.")
            return ClientConnectionConfirmResponseDTO(
                success=False,
                connection_id=request.connection_id,
                status="UNKNOWN",
                code=ValidationCode.CONNECTION_NOT_FOUND,
                message="Connection record not found.",
            )

        if connection.access_token_id != access_token.id:
            logger.warning(
                "Connection confirmation failed: access token %s does not own connection %s.",
                access_token.id,
                connection.public_id,
            )
            return ClientConnectionConfirmResponseDTO(
                success=False,
                connection_id=request.connection_id,
                status="UNAUTHORIZED",
                code=ValidationCode.TOKEN_NOT_FOUND,
                message="Access token does not match this connection.",
            )

        # Idempotency check: if already CONNECTED, return success without altering DB
        if connection.status == ConnectionStatus.CONNECTED:
            logger.info(f"Connection public_id {connection.public_id} is already in CONNECTED status (idempotent request).")
            connected_at_str = connection.connected_at.isoformat() if connection.connected_at else None
            return ClientConnectionConfirmResponseDTO(
                success=True,
                connection_id=connection.public_id,
                status=connection.status,
                connected_at=connected_at_str,
                message="Connection already confirmed.",
            )

        if connection.status in (ConnectionStatus.REVOKED, ConnectionStatus.EXPIRED):
            logger.warning(f"Connection confirmation failed: Connection public_id {connection.public_id} status is {connection.status}.")
            return ClientConnectionConfirmResponseDTO(
                success=False,
                connection_id=connection.public_id,
                status=connection.status,
                code=ValidationCode.CONNECTION_EXPIRED,
                message=f"Connection authorization is {connection.status.lower()}.",
            )

        # Expiration check: validate expires_at without altering DB status
        if connection.expires_at is not None:
            exp = connection.expires_at if connection.expires_at.tzinfo is not None else connection.expires_at.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if exp <= now:
                logger.warning(f"Connection confirmation failed: Connection public_id {connection.public_id} has expired.")
                return ClientConnectionConfirmResponseDTO(
                    success=False,
                    connection_id=connection.public_id,
                    status=connection.status,
                    code=ValidationCode.CONNECTION_EXPIRED,
                    message="Connection authorization has expired.",
                )

        now = datetime.now(timezone.utc)
        self.connection_repo.mark_connected(connection, connected_at=now)
        self.db.commit()

        # Domain event publication / log
        logger.info(
            f"[Domain Event] ClientConnectionConfirmed - Connection Public ID: {connection.public_id} | "
            f"Container ID: {connection.published_container_id} | "
            f"Token ID: {connection.access_token_id} | "
            f"Connected At: {now.isoformat()}"
        )

        return ClientConnectionConfirmResponseDTO(
            success=True,
            connection_id=connection.public_id,
            status=ConnectionStatus.CONNECTED,
            connected_at=now.isoformat(),
        )

