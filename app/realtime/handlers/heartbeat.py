from datetime import datetime, timezone
from app.realtime.models import Connection
from app.realtime.protocol import WebSocketMessage, WebSocketResponse
from app.services.agent_presence_service import AgentPresenceService


class HeartbeatHandler:
    @staticmethod
    async def handle(connection: Connection, message: WebSocketMessage) -> None:
        # Update last heartbeat time and refresh ephemeral TTL in Redis
        now = datetime.now(timezone.utc)
        connection.last_heartbeat = now
        AgentPresenceService().mark_online(connection.environment_id, last_ping=now)

        # Respond to heartbeat
        response = WebSocketResponse(
            request_id=message.request_id,
            origin="cloud",
            success=True,
            type="heartbeat.response",
            payload={}
        )
        await connection.websocket.send_text(response.model_dump_json())
