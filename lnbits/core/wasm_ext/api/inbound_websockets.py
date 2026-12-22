from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from time import monotonic
from typing import Any
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from loguru import logger
from starlette.websockets import WebSocketState

from lnbits.core.crud.extensions import get_installed_extension
from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import InstallableExtension
from lnbits.settings import settings

from .internal_websockets import InternalWebsocket
from .websockets import WEBSOCKET_CLIENT_MAX_MESSAGES_PER_SECOND

WEBSOCKET_SEND_TIMEOUT_SECONDS = 5.0


@dataclass
class InboundConnection:
    extension_id: str
    handler: str
    websocket: WebSocket | InternalWebsocket
    id: str = field(default_factory=lambda: uuid4().hex)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    accepted: bool = False
    revoked: bool = False
    closed: bool = False

    async def accept(self) -> None:
        async with self.write_lock:
            self.check_event("connect")
            if not isinstance(self.websocket, InternalWebsocket):
                await self.websocket.accept()
            self.accepted = True

    async def close(self, code: int) -> None:
        async with self.write_lock:
            self.closed = True
            if isinstance(self.websocket, InternalWebsocket):
                await self.websocket.close(code)
            elif WebSocketState.DISCONNECTED not in (
                self.websocket.client_state,
                self.websocket.application_state,
            ):
                try:
                    await self.websocket.close(code=code)
                except (WebSocketDisconnect, OSError):
                    pass

    def check_event(self, event: str) -> None:
        if (
            not settings.lnbits_running
            or self.revoked
            or (self.closed and event != "closed")
        ):
            raise PermissionError("Inbound WebSocket is closed.")
        if event != "closed" and isinstance(self.websocket, InternalWebsocket):
            self.websocket.check_active()


class InboundWebsockets:
    def __init__(self) -> None:
        self.connections: dict[str, InboundConnection] = {}
        self._listener_sessions: dict[str, str] = {}

    async def serve(self, extension_id: str, websocket: WebSocket) -> None:
        from lnbits.core.services.extensions import resolve_wasm_runtime_limits

        try:
            installed, handler = await check_inbound_access(extension_id)
        except PermissionError:
            await websocket.close(code=1008)
            return
        limits = resolve_wasm_runtime_limits(installed)
        conn = self.reserve(extension_id, handler, websocket, limits)
        if conn is None:
            await websocket.close(code=1013)
            return
        await self.serve_reserved(conn, limits["wasm_runtime_max_request_bytes"])

    def reserve(
        self,
        extension_id: str,
        handler: str,
        websocket: WebSocket | InternalWebsocket,
        limits: dict[str, int],
    ) -> InboundConnection | None:
        limit = limits["wasm_runtime_max_websockets_per_user"]
        # Reserve before awaiting authorization, including handshakes in the quota.
        if (
            limit
            and sum(c.extension_id == extension_id for c in self.connections.values())
            >= limit
        ):
            return None
        conn = InboundConnection(extension_id, handler, websocket)
        self.connections[conn.id] = conn
        return conn

    async def serve_reserved(self, conn: InboundConnection, max_bytes: int) -> None:
        websocket = conn.websocket
        code = 1000
        try:
            if isinstance(websocket, InternalWebsocket):
                token = None
                async with asyncio.timeout(10):
                    decision = await self._dispatch(conn, "connect", token=token)
            else:
                token = websocket.path_params.get("token")
                decision = await self._dispatch(conn, "connect", token=token)
            if decision.get("accept") is not True:
                code = 1008
                return
            await conn.accept()
            await self._dispatch(conn, "connected", token=token)
            code = await self._listen(conn, max_bytes)
        except WebSocketDisconnect as exc:
            code = exc.code
        except PermissionError:
            code = 1008
        except Exception as exc:
            logger.debug(
                "Inbound WebSocket {} failed ({})", conn.id, type(exc).__name__
            )
            code = 1011
        finally:
            try:
                await conn.close(code)
                if conn.accepted and not conn.revoked and settings.lnbits_running:
                    await self._dispatch(conn, "closed", code=code)
            except PermissionError:
                pass  # Revoked callbacks must not run.
            except Exception as exc:
                logger.debug(
                    "Inbound WebSocket {} cleanup failed ({})",
                    conn.id,
                    type(exc).__name__,
                )
            finally:
                self.connections.pop(conn.id, None)

    async def send(self, extension_id: str, connection_id: str, text: str) -> None:
        conn = await self._client(extension_id, connection_id)
        async with conn.write_lock:
            if conn.closed or conn.revoked:
                raise ValueError("Inbound WebSocket is closed.")
            try:
                async with asyncio.timeout(WEBSOCKET_SEND_TIMEOUT_SECONDS):
                    await conn.websocket.send_text(text)
                return
            except TimeoutError:
                # Reject queued sends before releasing the lock to close the socket.
                conn.closed = True
        await conn.close(1008 if conn.revoked else 1011)
        raise ValueError("Inbound WebSocket send timed out.")

    async def close(self, extension_id: str, connection_id: str) -> None:
        conn = await self._client(extension_id, connection_id)
        await conn.close(1000)

    async def stop(self, extension_id: str | None = None) -> None:
        from lnbits.core.services.extensions import notify_wasm_capacity_changed

        clients = [
            c
            for c in self.connections.values()
            if extension_id is None or c.extension_id == extension_id
        ]
        # No closed callback is allowed after listen revocation. A fresh
        # listener generation lets the receiver invalidate persisted IDs.
        if extension_id is None:
            self._listener_sessions.clear()
        else:
            self._listener_sessions.pop(extension_id, None)
        for conn in clients:
            conn.revoked = True
        if clients:
            notify_wasm_capacity_changed()
        await asyncio.gather(*(conn.close(1008) for conn in clients))

    async def apply_admin_settings(self) -> None:
        for ext_id in {c.extension_id for c in self.connections.values()}:
            if (
                settings.lnbits_extensions_deactivate_all
                or not settings.is_admin_extension(ext_id)
            ):
                await self.stop(ext_id)

    async def _client(self, extension_id: str, connection_id: str) -> InboundConnection:
        await check_inbound_access(extension_id)
        conn = self.connections.get(connection_id)
        if (
            not conn
            or conn.extension_id != extension_id
            or not conn.accepted
            or conn.revoked
            or conn.closed
        ):
            raise ValueError("Unknown inbound WebSocket connection.")
        return conn

    async def _listen(self, conn: InboundConnection, max_bytes: int) -> int:
        timestamps: deque[float] = deque()
        while settings.lnbits_running and not conn.closed:
            frame = await conn.websocket.receive()
            if frame["type"] == "websocket.disconnect":
                return frame["code"]
            text = frame.get("text")
            if not isinstance(text, str):
                return 1003
            if max_bytes and len(text.encode()) > max_bytes:
                return 1009
            now = monotonic()
            while timestamps and now - timestamps[0] >= 1:
                timestamps.popleft()
            if len(timestamps) >= WEBSOCKET_CLIENT_MAX_MESSAGES_PER_SECOND:
                return 1008
            timestamps.append(now)
            await self._dispatch(conn, "message", text=text)
        return 1000

    async def _dispatch(
        self, conn: InboundConnection, event: str, **fields: Any
    ) -> dict:
        from lnbits.core.services.extensions import WasmInvocationCapacityError
        from lnbits.core.wasm_ext.wasm.invoke import invoke_wasm_extension_export

        internal = isinstance(conn.websocket, InternalWebsocket)
        if isinstance(conn.websocket, InternalWebsocket):
            fields["internalExtensionId"] = conn.websocket.caller_id
            if event == "connected":
                fields["internalSessionId"] = self._listener_sessions.setdefault(
                    conn.extension_id, uuid4().hex
                )
        while settings.lnbits_running and not conn.revoked:
            _, handler = await check_inbound_access(conn.extension_id)
            if handler != conn.handler:
                raise PermissionError("Inbound WebSocket handler changed.")
            conn.check_event(event)
            try:
                return await invoke_wasm_extension_export(
                    conn.extension_id,
                    handler,
                    {"type": event, "connectionId": conn.id, **fields},
                    owner_id=f"extension:{conn.extension_id}",
                    context=(
                        "websocket-handshake" if event == "connect" else "websocket"
                    ),
                    trigger_type="websocket",
                    event_type=event,
                    on_admitted=lambda: conn.check_event(event),
                )
            except WasmInvocationCapacityError as exc:
                if event == "connect" and not internal:
                    raise
                await exc.capacity_changed.wait()
        raise PermissionError("Inbound WebSocket is unavailable.")


inbound_websockets = InboundWebsockets()


async def check_inbound_access(extension_id: str) -> tuple[InstallableExtension, str]:
    installed = await get_installed_extension(extension_id)
    extension = core_app_extra.wasm_extension_registry.get(extension_id)
    handler = extension.config.events.on_websocket_client if extension else None
    if (
        not settings.lnbits_running
        or settings.lnbits_extensions_deactivate_all
        or not installed
        or not installed.active
        or not installed.is_admin_only
        or not handler
        or not any(p.id == "websocket.listen" for p in installed.permissions)
    ):
        raise PermissionError(
            "Inbound WebSockets require an active, approved admin-only extension."
        )
    return installed, handler
