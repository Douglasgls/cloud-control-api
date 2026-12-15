import logging
from typing import Awaitable, Callable

from app.realtime.models import Connection
from app.realtime.protocol import WebSocketMessage

logger = logging.getLogger(__name__)


HandlerFunc = Callable[[Connection, WebSocketMessage], Awaitable[None]]


class Dispatcher:
    def __init__(self) -> None:
        self._handlers: dict[str, HandlerFunc] = {}

    def register(self, message_type: str, handler: HandlerFunc) -> None:
        self._handlers[message_type] = handler

    async def dispatch(self, connection: Connection, message: WebSocketMessage) -> None:
        handler = self._handlers.get(message.type)
        if handler:
            await handler(connection, message)
        else:
            logger.warning("No handler registered for WebSocket message type: %s", message.type)
