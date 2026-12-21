import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from uuid import uuid4
from fastapi import WebSocket


@dataclass
class Connection:
    environment_id: str
    user_id: int
    connected_at: datetime
    last_heartbeat: datetime
    websocket: WebSocket
    pending_requests: dict[str, asyncio.Future] = field(default_factory=dict)
    
    async def request(self, message_type: str, payload: dict, timeout: float = 30.0) -> dict:
        # Import local to avoid circular imports during startup
        from app.realtime.protocol import WebSocketMessage

        req_id = str(uuid4())
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.pending_requests[req_id] = fut

        msg = WebSocketMessage(
            request_id=req_id,
            type=message_type,
            payload=payload,
            origin="cloud",
        )
        try:
            await self.websocket.send_text(msg.model_dump_json())
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self.pending_requests.pop(req_id, None)
