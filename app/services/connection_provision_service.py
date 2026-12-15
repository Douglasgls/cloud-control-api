import logging
from typing import Optional, Tuple

from sqlalchemy.orm import Session

from app.dtos.client_connection import AuthorizedConnectionContext
from app.models.connection import Connection
from app.models.connection_status import ConnectionStatus
from app.models.headscale_preauth_key import HeadscalePreAuthKey
from app.repositories.connection_repository import ConnectionRepository
from app.services.headscale.policy_service import HeadscalePolicyService, client_acl_tag
from app.services.headscale.provisioning_service import HeadscaleProvisioningService

from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)


class ConnectionProvisionService:
    """Service responsible for client connection provisioning.
    
    Guarantees the Headscale user, requests a new PreAuthKey from Headscale,
    persists the PreAuthKey, and creates a Connection authorization record.
    """

    def __init__(
        self,
        db: Session,
        provisioning_service: Optional[HeadscaleProvisioningService] = None,
        connection_repo: Optional[ConnectionRepository] = None,
    ) -> None:
        self.db = db
        self.provisioning_service = provisioning_service or HeadscaleProvisioningService(db)
        self.connection_repo = connection_repo or ConnectionRepository(db)

    def provision(
        self, context: AuthorizedConnectionContext
    ) -> Tuple[Connection, HeadscalePreAuthKey]:
        if not context.environment or not context.published_container or not context.access_token:
            raise ValueError("Context is missing required entities for connection provisioning.")

        logger.info(
            f"Provisioning client connection for container '{context.published_container.id}' "
            f"in environment '{context.environment.id}'..."
        )

        # Expire any previous PENDING connections for this access token
        previous_connections = self.connection_repo.list_by_access_token(context.access_token.id)
        for prev in previous_connections:
            if prev.status == ConnectionStatus.PENDING:
                prev.status = ConnectionStatus.EXPIRED

        # 1 & 2: Sync granular ACL policy and request brand new tagged PreAuthKey
        HeadscalePolicyService(self.db).sync_policy()
        preauth_key = self.provisioning_service.create_preauth_key(
            environment_id=context.environment.id,
            published_container_id=context.published_container.id,
            reusable=False,
            ephemeral=False,
            acl_tags=[client_acl_tag(context.published_container.id)],
        )

        # Set connection expiration (5 minutes default TTL for handshake completion)
        now_utc = datetime.now(timezone.utc)
        ttl_expires_at = now_utc + timedelta(minutes=5)
        if preauth_key.expiration:
            key_exp = (
                preauth_key.expiration
                if preauth_key.expiration.tzinfo is not None
                else preauth_key.expiration.replace(tzinfo=timezone.utc)
            )
            if key_exp < ttl_expires_at:
                ttl_expires_at = key_exp

        # 3 & 4: Create Connection record in DB (status=PENDING)
        connection = self.connection_repo.create(
            published_container_id=context.published_container.id,
            access_token_id=context.access_token.id,
            headscale_preauth_key_id=preauth_key.id,
            status=ConnectionStatus.PENDING,
            expires_at=ttl_expires_at.replace(tzinfo=None),
        )

        self.db.commit()
        logger.info(f"Client connection provisioned successfully (Connection ID: {connection.id}).")

        return connection, preauth_key
