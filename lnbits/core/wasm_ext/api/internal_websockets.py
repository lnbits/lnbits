from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import ExtensionPermission


def permits_connection(
    permissions: list[ExtensionPermission], target_id: str | None
) -> bool:
    if target_id is None:
        return any(p.id == "websocket.connect" for p in permissions)
    return any(
        p.id == "websocket.connect_internal" and {"id": target_id} in (p.policies or [])
        for p in permissions
    )


class InternalQueueFullError(ValueError):
    """The slow peer is disconnected so it can resubscribe on a fresh link."""


class InternalOpenError(ValueError):
    """Stable failure code for a guest that can retry a named open."""


@dataclass
class InternalWebsocket:
    caller_id: str
    target_id: str
    caller_session: str
    target_session: str
    caller_limit: int
    target_limit: int
    close_code: int | None = None
    requests: asyncio.Queue[str | None] = field(
        default_factory=lambda: asyncio.Queue(32)
    )
    replies: asyncio.Queue[str | None] = field(
        default_factory=lambda: asyncio.Queue(32)
    )

    def check_active(self) -> None:
        registry = core_app_extra.wasm_extension_registry
        caller = registry.get(self.caller_id)
        target = registry.get(self.target_id)
        if (
            self.close_code is not None
            or not caller
            or caller.session_id != self.caller_session
            or not target
            or target.session_id != self.target_session
        ):
            raise PermissionError("Internal WebSocket is closed.")

    async def send(self, text: str) -> None:
        await self._enqueue(self.requests, text, self.target_limit)

    async def send_text(self, text: str) -> None:
        await self._enqueue(self.replies, text, self.caller_limit)

    async def receive(self) -> dict:
        text = await self.requests.get()
        if text is None:
            return {"type": "websocket.disconnect", "code": self.close_code}
        return {"type": "websocket.receive", "text": text}

    async def close(self, code: int = 1000) -> None:
        from lnbits.core.services.extensions import notify_wasm_capacity_changed

        if self.close_code is not None:
            return
        self.close_code = code
        # Both readers may be idle or waiting for an invocation slot. Never wait
        # on a consumer that might itself be executing a guest host call.
        for queue in (self.requests, self.replies):
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)
        notify_wasm_capacity_changed()

    async def _enqueue(
        self, queue: asyncio.Queue[str | None], text: str, limit: int
    ) -> None:
        self.check_active()
        if limit and len(text.encode()) > limit:
            raise ValueError("Internal WebSocket message is too large.")
        try:
            queue.put_nowait(text)
        except asyncio.QueueFull:
            await self.close(1013)
            raise InternalQueueFullError("Internal WebSocket queue is full.") from None
