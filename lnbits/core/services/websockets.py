from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from loguru import logger

from lnbits.settings import settings


@dataclass
class WebsocketConnection:
    item_id: str
    websocket: WebSocket
    check_access: Callable[[], Awaitable[None]] | None = None


class WebsocketConnectionManager:
    def __init__(self) -> None:
        self.active_connections: list[WebsocketConnection] = []

    async def connect(
        self,
        item_id: str,
        websocket: WebSocket,
        check_access: Callable[[], Awaitable[None]] | None = None,
    ) -> WebsocketConnection:
        logger.debug(f"Websocket connected to {item_id}")
        await websocket.accept()
        conn = WebsocketConnection(
            item_id=item_id,
            websocket=websocket,
            check_access=check_access,
        )
        self.active_connections.append(conn)
        return conn

    async def listen(self, conn: WebsocketConnection) -> None:
        try:
            while settings.lnbits_running:
                await conn.websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            self.active_connections.remove(conn)
            logger.debug(f"WS disconnected from {conn.item_id}")

    def get_connections(self, item_id: str) -> list[WebsocketConnection]:
        conns = []
        for conn in self.active_connections:
            if conn.item_id == item_id:
                conns.append(conn)
        return conns

    def has_connection(self, item_id: str) -> bool:
        return len(self.get_connections(item_id)) > 0

    async def send(self, item_id: str, data: str) -> None:
        for conn in self.get_connections(item_id):
            try:
                if conn.check_access:
                    try:
                        await conn.check_access()
                    except HTTPException:
                        await conn.websocket.close(code=1008)
                        continue
                await conn.websocket.send_text(data)
            except (WebSocketDisconnect, RuntimeError):
                # The listener can disconnect while a notification is in flight.
                continue


websocket_manager = WebsocketConnectionManager()
payment_websocket_manager = WebsocketConnectionManager()
wallet_websocket_manager = WebsocketConnectionManager()


# deprecated import and use `websocket_manager.send()` instead
async def websocket_updater(item_id: str, data: str) -> None:
    return await websocket_manager.send(item_id, data)
