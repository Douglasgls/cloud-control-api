import asyncio
import logging
from datetime import datetime, timezone
from app.realtime.models import Connection
from app.realtime.protocol import WebSocketMessage, WebSocketResponse, WebSocketError, WebSocketErrorDetail
from app.db.database import SessionLocal
from app.services.headscale.node_service import HeadscaleNodeService

logger = logging.getLogger(__name__)


def _fetch_headscale_nodes_for_environment(environment_id: str) -> tuple[str, list]:
    from sqlalchemy import select

    from app.integrations.headscale.mapper import extract_node_tags
    from app.models.published_container import PublishedContainer
    from app.repositories.headscale_user_repository import HeadscaleUserRepository
    from app.services.headscale.policy_service import client_acl_tag, container_acl_tag

    with SessionLocal() as db:
        node_service = HeadscaleNodeService(db)
        user_repo = HeadscaleUserRepository(db)
        db_user = user_repo.get_by_environment(environment_id)
        headscale_username = db_user.name if db_user else f"env_{environment_id}"

        container_ids = list(
            db.scalars(
                select(PublishedContainer.id).where(PublishedContainer.environment_id == environment_id)
            ).all()
        )
        env_tags: set[str] = set()
        for cid in container_ids:
            env_tags.add(container_acl_tag(cid))
            env_tags.add(client_acl_tag(cid))

        all_nodes = node_service.list(user=None)
        api_nodes = [
            node
            for node in all_nodes
            if (node.user and node.user.name == headscale_username)
            or any(t in env_tags for t in extract_node_tags(node))
        ]
        return headscale_username, api_nodes


class NodeSyncHandler:
    @staticmethod
    async def handle(connection: Connection, message: WebSocketMessage) -> None:
        if not connection.environment_id:
            logger.error("Connection lacks environment_id for node.sync.request")
            return
            
        req_id = message.request_id or "legacy"
        logger.info("Processing node.sync.request for environment %s", connection.environment_id)
        
        try:
            headscale_username, api_nodes = await asyncio.to_thread(
                _fetch_headscale_nodes_for_environment,
                connection.environment_id,
            )
                
            payload_nodes = []
            for node in api_nodes:
                # Parse dates
                last_seen_str = node.last_seen.isoformat().replace("+00:00", "Z") if node.last_seen else "N/A"
                expiry_str = node.expiry.isoformat().replace("+00:00", "Z") if node.expiry else "N/A"

                # Verify expiration
                is_expired = False
                if node.expiry and node.expiry < datetime.now(timezone.utc):
                    is_expired = True

                # IPv4 tailscale IP
                tailscale_ip = None
                for ip in node.ip_addresses:
                    if "." in ip:  # Basic IPv4 check
                        tailscale_ip = ip
                        break
                if not tailscale_ip and node.ip_addresses:
                    tailscale_ip = node.ip_addresses[0]

                # Note: We send null for api_local_container_id as per option 2
                payload_nodes.append({
                    "headscale_node_id": node.id,
                    "hostname": node.given_name or node.name,
                    "name": node.name,
                    "machine_key": node.machine_key,
                    "node_key": node.node_key,
                    "user": connection.environment_id,
                    "tags": node.valid_tags + node.forced_tags,
                    "tailscale_ip": tailscale_ip,
                    "ephemeral": False,  # Not directly provided by node list natively, defaulting
                    "last_seen": last_seen_str,
                    "expiration": expiry_str,
                    "online": node.online,
                    "expired": is_expired,
                    "api_local_container_id": None
                })

            response = WebSocketResponse(
                request_id=req_id,
                origin="cloud",
                type="node.sync.response",
                success=True,
                payload={"nodes": payload_nodes}
            )

            await connection.websocket.send_text(response.model_dump_json())

            if not payload_nodes:
                logger.info(
                    "Sent node.sync.response with EMPTY snapshot (0 nodes found in Headscale for user %s) - Environment %s",
                    headscale_username,
                    connection.environment_id,
                )
            else:
                logger.info(
                    "Sent node.sync.response with %d nodes for environment %s",
                    len(payload_nodes),
                    connection.environment_id,
                )

        except Exception as e:
            logger.error(f"Failed to process node.sync.request: {e}", exc_info=True)
            error_response = WebSocketError(
                request_id=req_id,
                origin="cloud",
                success=False,
                error=WebSocketErrorDetail(
                    code="INTERNAL_SERVER_ERROR",
                    message=f"Failed to process node sync request: {str(e)}"
                )
            )
            await connection.websocket.send_text(error_response.model_dump_json())
