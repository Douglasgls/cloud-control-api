import logging
from app.realtime.models import Connection
from app.realtime.protocol import WebSocketMessage, WebSocketResponse, WebSocketError, WebSocketErrorDetail
from app.realtime.dto.event import EventPublishDTO

logger = logging.getLogger(__name__)


class EventHandler:
    def __init__(self, realtime_manager) -> None:
        self.realtime_manager = realtime_manager

    async def handle(self, connection: Connection, message: WebSocketMessage) -> None:
        req_id = message.request_id or "legacy"

        # 1. Validate JWT / Connection identity
        if not connection.environment_id or not connection.user_id:
            logger.error("Connection lacks environment_id or user_id (unauthorized/invalid JWT)")
            error_response = WebSocketError(
                request_id=req_id,
                origin="cloud",
                success=False,
                error=WebSocketErrorDetail(
                    code="UNAUTHORIZED",
                    message="Connection is not authenticated"
                )
            )
            await connection.websocket.send_text(error_response.model_dump_json())
            return

        # 2. Validate Connection is active
        if not self.realtime_manager.connection_manager.is_connected(connection.environment_id):
            logger.error(f"Connection for environment {connection.environment_id} is not active")
            error_response = WebSocketError(
                request_id=req_id,
                origin="cloud",
                success=False,
                error=WebSocketErrorDetail(
                    code="DISCONNECTED",
                    message="Connection is not active"
                )
            )
            await connection.websocket.send_text(error_response.model_dump_json())
            return

        # 3. Validate Payload (if type is event.publish)
        if message.type == "event.publish":
            try:
                EventPublishDTO.model_validate(message.payload)
                logger.info(
                    "[EVENT] Received event.publish (event=%s, resource=%s, env=%s)",
                    message.payload.get("event"),
                    message.payload.get("resource"),
                    connection.environment_id,
                )
            except Exception as e:
                logger.error("Payload validation failed for event.publish: %s", e)
                error_response = WebSocketError(
                    request_id=req_id,
                    origin="cloud",
                    success=False,
                    error=WebSocketErrorDetail(
                        code="VALIDATION_ERROR",
                        message=f"Invalid event publish payload: {str(e)}"
                    )
                )
                await connection.websocket.send_text(error_response.model_dump_json())
                return
        elif message.type == "environment.changed":
            logger.info("[EVENT] Received environment.changed (env=%s)", connection.environment_id)

        # 4. Respond ACK immediately
        ack = WebSocketResponse(
            request_id=req_id,
            origin="cloud",
            type=message.type or "ack",
            success=True,
            payload={}
        )
        await connection.websocket.send_text(ack.model_dump_json())
        logger.info(f"ACK sent for {message.type} (request_id={req_id})")

        # 5. Trigger environment sync asynchronously
        logger.info(f"Triggering environment sync for environment {connection.environment_id}")
        self.realtime_manager.trigger_environment_sync(connection)
