import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketException, status
import jwt
from jwt.exceptions import InvalidTokenError

from app.auth.blacklist import JWTBlacklistService
from app.auth.jwt import decode_access_token
from app.realtime.connection_manager import ConnectionManager
from app.realtime.dispatcher import Dispatcher
from app.realtime.manager import RealtimeManager
from app.realtime.handlers.heartbeat import HeartbeatHandler
from app.realtime.handlers.system import SystemHandler
from app.realtime.handlers.event_handler import EventHandler
from app.realtime.handlers.node_sync import NodeSyncHandler

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/ws", tags=["Realtime"])


# Dependências globais do módulo
connection_manager = ConnectionManager()
dispatcher = Dispatcher()

# Registrar handlers
dispatcher.register("heartbeat", HeartbeatHandler.handle)
dispatcher.register("system.info", SystemHandler.handle_info)

realtime_manager = RealtimeManager(connection_manager, dispatcher)

# Register event handlers
event_handler = EventHandler(realtime_manager)
dispatcher.register("event.publish", event_handler.handle)
dispatcher.register("environment.changed", event_handler.handle)
dispatcher.register("node.sync.request", NodeSyncHandler.handle)


async def get_token(
    websocket: WebSocket,
    token: Annotated[str | None, Query()] = None,
) -> str:
    """
    Extrai o JWT do agente priorizando o header `Authorization: Bearer <token>`
    para evitar exposição de credenciais na query string (logs de proxy/servidor).
    Mantém fallback temporário via query `?token=` com aviso de depreciação para
    compatibilidade com agentes ainda não atualizados.
    """
    auth_header = websocket.headers.get("authorization")
    if auth_header is not None:
        scheme, _, credentials = auth_header.strip().partition(" ")
        if scheme.lower() != "bearer" or not credentials.strip():
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="Invalid Authorization header",
            )
        return credentials.strip()

    if token:
        logger.warning(
            "[WS AUTH] Agent connected using deprecated '?token=' query parameter. "
            "Migrate agent to send 'Authorization: Bearer <token>' header."
        )
        return token

    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Missing token")


@router.websocket("/agent")
async def websocket_endpoint(
    websocket: WebSocket,
    token: Annotated[str, Depends(get_token)]
):
    try:
        payload = decode_access_token(token)
        if payload.get("type") != "agent":
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid token type")
        if JWTBlacklistService().is_revoked(payload.get("jti")):
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Token revoked")
        
        environment_id = payload.get("environment_id")
        user_id = payload.get("user_id")
        
        if not environment_id or not user_id:
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid token payload")
            
    except InvalidTokenError:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid token")

    await realtime_manager.start(websocket, environment_id, user_id)
