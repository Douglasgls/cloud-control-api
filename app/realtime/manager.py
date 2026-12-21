import asyncio
import json
import logging
from datetime import datetime, timezone
from fastapi import WebSocket, WebSocketDisconnect

from app.db.database import SessionLocal
from app.dtos.environment_sync import EnvironmentSnapshotDTO
from app.realtime.models import Connection
from app.realtime.connection_manager import ConnectionManager
from app.realtime.dispatcher import Dispatcher
from app.realtime.protocol import WebSocketMessage, WebSocketResponse
from app.services.agent_presence_service import AgentPresenceService
from app.services.environment_service import EnvironmentService
from app.services.environment_sync_service import EnvironmentSyncService
from app.services.headscale.provisioning_orchestrator import ProvisioningOrchestrator


logger = logging.getLogger(__name__)


class RealtimeManager:
    def __init__(self, connection_manager: ConnectionManager, dispatcher: Dispatcher) -> None:
        self.connection_manager = connection_manager
        self.dispatcher = dispatcher
        self._sync_locks: dict[str, asyncio.Lock] = {}
        self._sync_pending: set[str] = set()

    def _get_sync_lock(self, environment_id: str) -> asyncio.Lock:
        lock = self._sync_locks.get(environment_id)
        if lock is None:
            lock = asyncio.Lock()
            self._sync_locks[environment_id] = lock
        return lock

    def _update_environment_status(self, environment_id: str, is_online: bool, last_ping: datetime | None = None) -> None:
        with SessionLocal() as db:
            service = EnvironmentService(db)
            service.update_status(environment_id, is_online, last_ping)

    def _persist_snapshot_sync(self, environment_id: str, snapshot: EnvironmentSnapshotDTO) -> None:
        with SessionLocal() as db:
            sync_service = EnvironmentSyncService(db)
            sync_service.sync(environment_id, snapshot)

    async def _sync_environment(self, connection: Connection) -> None:
        try:
            logger.info("Sending environment.sync request to environment %s", connection.environment_id)
            response = await self.connection_manager.request_environment_sync(connection)

            if response.get("success"):
                payload = response.get("payload", {})
                logger.info(
                    "Received environment.sync response for %s (payload keys=%s)",
                    connection.environment_id,
                    list(payload.keys()),
                )
                snapshot = EnvironmentSnapshotDTO.model_validate(payload)
                logger.info(
                    "Parsed snapshot with %d published containers for environment %s",
                    len(snapshot.published_containers),
                    connection.environment_id,
                )

                await asyncio.to_thread(self._persist_snapshot_sync, connection.environment_id, snapshot)

                # Trigger Headscale Provisioning Orchestrator AFTER snapshot commit
                with SessionLocal() as db:
                    orchestrator = ProvisioningOrchestrator(db, self.connection_manager)
                    await orchestrator.orchestrate(connection.environment_id)
            else:
                logger.error("Agent returned error on environment.sync: %s", response.get("error"))

        except Exception as e:
            logger.error("Failed to sync environment %s: %s", connection.environment_id, str(e), exc_info=True)

    async def _run_serialized_sync(self, connection: Connection) -> None:
        env_id = connection.environment_id
        lock = self._get_sync_lock(env_id)
        async with lock:
            current_conn: Connection | None = connection
            while current_conn is not None:
                self._sync_pending.discard(env_id)
                await self._sync_environment(current_conn)
                if env_id not in self._sync_pending:
                    break
                # Se houve reconexão enquanto o sync anterior rodava, sincroniza a conexão mais recente.
                current_conn = self.connection_manager.active_connections.get(env_id)
                if current_conn is None:
                    self._sync_pending.discard(env_id)
                    break

    def trigger_environment_sync(self, connection: Connection) -> None:
        env_id = connection.environment_id
        lock = self._get_sync_lock(env_id)
        if lock.locked():
            self._sync_pending.add(env_id)
            logger.debug("Coalescing concurrent environment sync request for %s", env_id)
            return
        asyncio.create_task(self._run_serialized_sync(connection))

    async def start(self, websocket: WebSocket, environment_id: str, user_id: int) -> None:
        await websocket.accept()
        now = datetime.now(timezone.utc)
        connection = Connection(
            environment_id=environment_id,
            user_id=user_id,
            connected_at=now,
            last_heartbeat=now,
            websocket=websocket
        )
        
        previous_conn = self.connection_manager.active_connections.get(environment_id)
        self.connection_manager.connect(connection)
        if previous_conn is not None and previous_conn is not connection:
            for future in previous_conn.pending_requests.values():
                if not future.done():
                    future.cancel()
            previous_conn.pending_requests.clear()

        await asyncio.to_thread(self._update_environment_status, environment_id, is_online=True, last_ping=now)
        AgentPresenceService().mark_online(environment_id, last_ping=now)
        
        # Initiate environment sync as a background task
        self.trigger_environment_sync(connection)

        try:
            while True:
                data = await websocket.receive_text()
                try:
                    payload = json.loads(data)
                except Exception as e:
                    logger.error("Error parsing websocket message JSON: %s", e)
                    continue
                
                # Renew ephemeral presence in Redis (falls back to PostgreSQL if Redis unavailable)
                now = datetime.now(timezone.utc)
                connection.last_heartbeat = now
                if not AgentPresenceService().mark_online(environment_id, last_ping=now):
                    await asyncio.to_thread(self._update_environment_status, environment_id, is_online=True, last_ping=now)

                # Check if it's a Response (has 'success' field)
                if "success" in payload:
                    try:
                        response = WebSocketResponse.model_validate(payload)
                        future = connection.pending_requests.pop(response.request_id, None)
                        if future and not future.done():
                            future.set_result(payload)
                        else:
                            logger.warning("Received response for unknown or already completed request_id: %s", response.request_id)
                    except Exception as e:
                        logger.error("Error validating WebSocketResponse: %s", e)
                else:
                    # It is a Request from Agent
                    try:
                        message = WebSocketMessage.model_validate(payload)
                        await self.dispatcher.dispatch(connection, message)
                    except Exception as e:
                        logger.error("Error validating WebSocketMessage: %s", e)
                
        except WebSocketDisconnect:
            logger.info("WebSocket disconnected cleanly for environment %s", environment_id)
        except Exception as exc:
            logger.warning("WebSocket terminated unexpectedly for environment %s: %s", environment_id, exc)
        finally:
            for future in connection.pending_requests.values():
                if not future.done():
                    future.cancel()
            connection.pending_requests.clear()

            removed = self.connection_manager.disconnect(environment_id, connection=connection)
            if removed:
                AgentPresenceService().mark_offline(environment_id)
                await asyncio.to_thread(
                    self._update_environment_status,
                    environment_id,
                    is_online=False,
                    last_ping=datetime.now(timezone.utc),
                )
                lock = self._sync_locks.get(environment_id)
                if lock is not None and not lock.locked():
                    self._sync_locks.pop(environment_id, None)
                    self._sync_pending.discard(environment_id)
