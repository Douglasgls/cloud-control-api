from typing import Optional

from sqlalchemy.orm import Session

from app.dtos.client_connection import (
    ClientConnectionRequestDTO,
    ClientConnectionResponseDTO,
)
from app.services.client_connection_resolver import ClientConnectionResolver
from app.services.connection_audit_service import ConnectionAuditService
from app.services.connection_provision_service import ConnectionProvisionService
from app.services.connection_response_builder import ConnectionResponseBuilder
from app.services.container_access_authorization_service import (
    ContainerAccessAuthorizationService,
)
from app.worker.queue import TaskQueueService


class ClientConnectionService:
    """High-level coordinator for client connection authorization workflow."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.resolver = ClientConnectionResolver(db)
        self.authorization_service = ContainerAccessAuthorizationService()
        self.provision_service = ConnectionProvisionService(db)
        self.audit_service = ConnectionAuditService(db)
        self.response_builder = ConnectionResponseBuilder()

    def connect(
        self,
        request: ClientConnectionRequestDTO,
        client_ip: Optional[str] = None,
    ) -> ClientConnectionResponseDTO:
        context = self.resolver.resolve(request.access_token)
        validation_result = self.authorization_service.authorize(context)

        connection = None
        preauth_key = None

        if validation_result.allowed:
            connection, preauth_key = self.provision_service.provision(context)
            queue = TaskQueueService()
            if connection is not None and connection.expires_at is not None:
                queue.enqueue_sync(
                    "expire_connection_job",
                    connection.id,
                    defer_until=connection.expires_at,
                    job_id=f"expire-conn:{connection.id}",
                )
            if (
                context is not None
                and getattr(context, "access_token", None) is not None
                and context.access_token.expires_at is not None
            ):
                queue.enqueue_sync(
                    "revoke_token_sessions_job",
                    context.access_token.id,
                    "token_expired",
                    defer_until=context.access_token.expires_at,
                    job_id=f"revoke-token:{context.access_token.id}",
                )

        self.audit_service.record_attempt(
            result=validation_result,
            raw_token=request.access_token,
            ip_address=client_ip,
        )

        return self.response_builder.build(
            result=validation_result,
            context=context,
            connection=connection,
            preauth_key=preauth_key,
        )

