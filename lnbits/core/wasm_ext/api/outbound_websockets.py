from __future__ import annotations

import asyncio
import socket
import ssl
from dataclasses import dataclass, field
from functools import partial
from typing import Any
from uuid import uuid4

import httpx
from loguru import logger
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from lnbits.core.crud.extensions import get_installed_extension, get_user_extension
from lnbits.core.crud.users import get_account
from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import InstallableExtension
from lnbits.core.models.users import Account
from lnbits.settings import settings
from lnbits.utils.safe_http import safe_websocket

from .inbound_websockets import (
    InboundConnection,
    check_inbound_access,
    inbound_websockets,
)
from .internal_websockets import (
    InternalOpenError,
    InternalWebsocket,
    permits_connection,
)


@dataclass
class OutboundConnection:
    extension_id: str
    user_id: str | None
    url: str
    name: str | None
    id: str = field(default_factory=lambda: uuid4().hex)
    ready: asyncio.Future[bool] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    socket: ClientConnection | InternalWebsocket | None = None
    target_id: str | None = None
    task: asyncio.Task[None] = field(init=False, repr=False)
    failure: str | None = None
    waiters: int = 0
    claimed: bool = False
    slot_released: bool = False

    def release_slot(self) -> None:
        self.slot_released = True


class OutboundWebsockets:
    def __init__(self) -> None:
        self.connections: dict[str, OutboundConnection] = {}

    async def open(
        self, extension_id: str, user_id: str | None, url: str, name: str | None
    ) -> str:
        try:
            target = httpx.URL(url)
        except httpx.InvalidURL:
            raise ValueError("Invalid WebSocket URL.") from None
        if (
            target.scheme != "wss"
            or not target.host
            or target.userinfo
            or target.fragment
        ):
            raise ValueError(
                "WebSockets require a wss:// URL without credentials or a fragment."
            )
        url = str(target)
        endpoint = str(target.copy_with(path="", query=None))
        installed, _, _ = await _check_access(extension_id, user_id)
        try:
            conn = self._lookup(installed, extension_id, user_id, url, name)
        except InternalOpenError as exc:
            detail = (
                "connection limit reached"
                if str(exc) == "limit"
                else "name already belongs to a different destination"
            )
            raise ValueError(f"Cannot open WebSocket {endpoint}: {detail}.") from None
        if not conn:
            conn = OutboundConnection(extension_id, user_id, url, name)
            conn.task = asyncio.create_task(self._listen(conn))
            self.connections[conn.id] = conn
            conn.task.add_done_callback(partial(self._discard, conn))

        conn.waiters += 1
        try:
            if not await asyncio.shield(conn.ready):
                reason = conn.failure or "connection closed"
                raise ValueError(f"Cannot open WebSocket {endpoint}: {reason}")
            conn.claimed = True
            return conn.id
        finally:
            conn.waiters -= 1
            # A cancelled caller must not strand a socket or cancel another
            # caller's pending handshake for the same name.
            if not conn.waiters and not conn.claimed and not conn.task.done():
                conn.release_slot()
                conn.task.cancel()
                await asyncio.gather(conn.task, return_exceptions=True)

    async def open_internal(
        self, extension_id: str, user_id: str | None, target_id: str, name: str | None
    ) -> str:
        from lnbits.core.services.extensions import resolve_wasm_runtime_limits

        installed, _, _ = await _check_access(extension_id, user_id, target_id)
        caller = core_app_extra.wasm_extension_registry.get(extension_id)
        try:
            target, handler = await check_inbound_access(target_id)
        except PermissionError:
            raise InternalOpenError("unavailable") from None
        receiver = core_app_extra.wasm_extension_registry.get(target_id)
        if not caller or not receiver:
            raise InternalOpenError("unavailable")

        # Reserve both ends atomically. Admission runs in its own task, so an
        # opening guest never waits for another invocation or owner lock.
        url = f"internal:{target_id}"
        existing = self._lookup(installed, extension_id, user_id, url, name)
        if existing:
            return existing.id
        limits = resolve_wasm_runtime_limits(target)
        link = InternalWebsocket(
            extension_id,
            target_id,
            caller.session_id,
            receiver.session_id,
            resolve_wasm_runtime_limits(installed)["wasm_runtime_max_request_bytes"],
            limits["wasm_runtime_max_request_bytes"],
        )
        client = inbound_websockets.reserve(target_id, handler, link, limits)
        if not client:
            raise InternalOpenError("limit")
        conn = OutboundConnection(
            extension_id,
            user_id,
            url,
            name,
            id=f"internal-{uuid4().hex}",
            socket=link,
            target_id=target_id,
        )
        conn.ready.set_result(True)
        conn.task = asyncio.create_task(self._listen_internal(conn, client, link))
        self.connections[conn.id] = conn
        conn.task.add_done_callback(partial(self._discard, conn, client=client))
        return conn.id

    async def send(
        self, extension_id: str, user_id: str | None, connection_id: str, text: str
    ) -> None:
        socket = await self._owned_socket(extension_id, user_id, connection_id)
        try:
            await socket.send(text)
        except ConnectionClosed:
            raise ValueError("Outbound WebSocket is closed.") from None

    async def close(
        self, extension_id: str, user_id: str | None, connection_id: str
    ) -> None:
        socket = await self._owned_socket(extension_id, user_id, connection_id)
        await socket.close()

    async def stop(
        self, extension_id: str | None = None, user_id: str | None = None
    ) -> None:
        await self._cancel(
            [
                c.task
                for c in self.connections.values()
                if (extension_id is None or c.extension_id == extension_id)
                and (user_id is None or c.user_id == user_id)
            ]
        )

    async def apply_permissions(self, installed: InstallableExtension) -> None:
        await self._cancel(
            [
                c.task
                for c in self.connections.values()
                if c.extension_id == installed.id
                and not permits_connection(installed.permissions, c.target_id)
            ]
        )

    async def apply_admin_settings(self) -> None:
        denied = []
        for conn in list(self.connections.values()):
            if (
                settings.lnbits_extensions_deactivate_all
                or not settings.is_admin_extension(conn.extension_id)
            ):
                denied.append(conn.task)
            elif conn.user_id and not settings.is_admin_user(conn.user_id):
                entry = await get_user_extension(conn.user_id, conn.extension_id)
                if not entry or not entry.active or not entry.admin_access_granted:
                    denied.append(conn.task)
        await self._cancel(denied)

    def _lookup(
        self,
        installed: InstallableExtension,
        extension_id: str,
        user_id: str | None,
        url: str,
        name: str | None,
    ) -> OutboundConnection | None:
        from lnbits.core.services.extensions import resolve_wasm_runtime_limits

        count = 0
        for conn in self.connections.values():
            if (
                conn.extension_id != extension_id
                or conn.user_id != user_id
                or conn.slot_released
                or conn.task.done()
            ):
                continue
            count += 1
            if (
                name is not None
                and conn.name == name
                and (
                    not conn.ready.done()
                    or (conn.socket and conn.socket.close_code is None)
                )
            ):
                if conn.url != url:
                    raise InternalOpenError("conflict")
                return conn
        limit = resolve_wasm_runtime_limits(installed)[
            "wasm_runtime_max_websockets_per_user"
        ]
        if limit and count >= limit:
            raise InternalOpenError("limit")
        return None

    async def _cancel(self, tasks: list[asyncio.Task[None]]) -> None:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _owned_socket(
        self, extension_id: str, user_id: str | None, connection_id: str
    ) -> ClientConnection | InternalWebsocket:
        conn = self.connections.get(connection_id)
        if (
            not conn
            or conn.extension_id != extension_id
            or conn.user_id != user_id
            or not conn.socket
        ):
            raise ValueError("Unknown outbound WebSocket connection.")
        socket = conn.socket
        await _check_access(extension_id, user_id, conn.target_id)
        if conn.target_id:
            await check_inbound_access(conn.target_id)
        return socket

    async def _listen_internal(
        self,
        conn: OutboundConnection,
        client: InboundConnection,
        link: InternalWebsocket,
    ) -> None:
        # A caller may have lost its grant while checking the target or before
        # this task first ran. Recheck before forwarding even the handshake.
        try:
            await _check_access(conn.extension_id, conn.user_id, conn.target_id)
            link.check_active()
        except PermissionError:
            await link.close(1008)
            conn.socket = None
            await _notify_closed(conn, link.close_code or 1008, "Access denied")
            return
        server = asyncio.create_task(
            inbound_websockets.serve_reserved(client, link.target_limit)
        )
        try:
            while settings.lnbits_running:
                message = await link.replies.get()
                if message is None:
                    break
                await _dispatch(conn, {"type": "message", "text": message})
        except PermissionError:
            await link.close(1008)
        except Exception:
            await link.close(1011)
        finally:
            await link.close(1001)
            conn.socket = None
            try:
                async with asyncio.timeout(10):
                    await server
            except TimeoutError:
                logger.debug("Internal WebSocket cleanup timed out for {}", conn.id)
        code = link.close_code or 1006
        reason = {
            1000: "",
            1008: "Access denied",
            1011: "WebSocket callback failed",
        }.get(code, "Connection closed")
        await _notify_closed(conn, code, reason)

    async def _listen(self, conn: OutboundConnection) -> None:
        endpoint = str(httpx.URL(conn.url).copy_with(path="", query=None))
        code, reason = 1006, "Connection lost"
        try:
            # Recheck after reservation so disablement also covers in-flight opens.
            await _check_access(conn.extension_id, conn.user_id)
            async with safe_websocket(conn.url, apply_callback_rules=False) as socket:
                conn.socket = socket
                conn.ready.set_result(True)
                try:
                    while settings.lnbits_running:
                        message = await socket.recv()
                        if not isinstance(message, str):
                            code, reason = 1003, "Unsupported binary message"
                            await socket.close(code, reason)
                            break
                        await _dispatch(conn, {"type": "message", "text": message})
                except ConnectionClosed:
                    code, reason = socket.close_code or 1006, socket.close_reason or ""
                except PermissionError:
                    code, reason = 1008, "Access denied"
                    await socket.close(code, reason)
                except Exception:
                    code, reason = 1011, "WebSocket callback failed"
                    await socket.close(code, reason)
        except Exception as exc:
            conn.failure = _websocket_failure(exc)
            logger.warning(
                "WASM WebSocket extension={} endpoint={} failed: {}",
                conn.extension_id,
                endpoint,
                conn.failure,
            )
        finally:
            conn.socket = None

        if conn.ready.done() and settings.lnbits_running:
            if code not in (1000, 1001):
                logger.warning(
                    "WASM WebSocket extension={} endpoint={} closed with code {}",
                    conn.extension_id,
                    endpoint,
                    code,
                )
            await _notify_closed(conn, code, reason)

    def _discard(
        self,
        conn: OutboundConnection,
        _task: asyncio.Task,
        *,
        client: InboundConnection | None = None,
    ) -> None:
        # A task cancelled before its first instruction runs has no finally block.
        if client:
            inbound_websockets.connections.pop(client.id, None)
        self.connections.pop(conn.id, None)
        if not conn.ready.done():
            conn.ready.set_result(False)


outbound_websockets = OutboundWebsockets()


async def _notify_closed(conn: OutboundConnection, code: int, reason: str) -> None:
    try:
        await _dispatch(conn, {"type": "closed", "code": code, "reason": reason})
    except Exception as exc:
        logger.debug(
            "WASM WebSocket {} close callback failed ({})", conn.id, type(exc).__name__
        )


async def _check_access(
    extension_id: str, user_id: str | None, target_id: str | None = None
) -> tuple[InstallableExtension, Account | None, str]:
    installed = await get_installed_extension(extension_id)
    extension = core_app_extra.wasm_extension_registry.get(extension_id)
    handler = extension.config.events.on_websocket if extension else None
    if (
        not settings.lnbits_running
        or settings.lnbits_extensions_deactivate_all
        or not installed
        or not installed.active
        or not installed.is_admin_only
        or not permits_connection(installed.permissions, target_id)
        or (
            target_id is not None
            and (
                target_id == extension_id
                or not extension
                or not permits_connection(extension.config.permissions, target_id)
            )
        )
        or not handler
    ):
        raise PermissionError(
            "Outbound WebSockets require an active, approved admin-only extension."
        )
    if user_id is None:
        return installed, None, handler
    account = await get_account(user_id)
    enabled = await get_user_extension(user_id, extension_id)
    if (
        not account
        or not account.activated
        or not installed.is_available_for_user(user_id, enabled)
        or not enabled
        or not enabled.active
    ):
        raise PermissionError("WebSocket owner no longer has access.")
    return installed, account, handler


async def _dispatch(conn: OutboundConnection, event: dict[str, Any]) -> None:
    from lnbits.core.services.extensions import WasmInvocationCapacityError

    from ..wasm.invoke import invoke_wasm_extension_export

    while settings.lnbits_running:
        _, user, handler = await _check_access(
            conn.extension_id, conn.user_id, conn.target_id
        )
        check = None
        if isinstance(conn.socket, InternalWebsocket):
            await check_inbound_access(conn.socket.target_id)
            check = conn.socket.check_active
            check()
        try:
            await invoke_wasm_extension_export(
                conn.extension_id,
                handler,
                {"connectionId": conn.id, **event},
                user=user,
                owner_id=None if user else f"extension:{conn.extension_id}",
                context="websocket",
                trigger_type="websocket",
                event_type=event["type"],
                # Bound pending close notices by the socket quota. Once admitted,
                # the close handler can use this slot to open its replacement.
                on_admitted=conn.release_slot if event["type"] == "closed" else check,
            )
            return
        except WasmInvocationCapacityError as exc:
            # The listener holds this event and reads the next only after delivery.
            await exc.capacity_changed.wait()
    raise PermissionError("LNbits is shutting down.")


def _websocket_failure(exc: Exception) -> str:
    # Exceptions and response bodies can contain credentials. Report transport
    # diagnostics from structured fields, without logging arbitrary peer text.
    if isinstance(exc, InvalidStatus):
        return f"handshake returned HTTP {exc.response.status_code}"
    if isinstance(exc.__cause__, socket.gaierror) or isinstance(exc, socket.gaierror):
        return "DNS lookup failed"
    if isinstance(exc, ValueError) and isinstance(exc.__cause__, TimeoutError):
        return "DNS lookup timed out"
    for error_type, description in (
        (TimeoutError, "connection timed out"),
        (ssl.SSLCertVerificationError, "TLS certificate verification failed"),
        (ssl.SSLError, "TLS negotiation failed"),
        (ConnectionRefusedError, "connection refused"),
        (InvalidHandshake, "invalid WebSocket handshake"),
        (PermissionError, "WebSocket access denied"),
        (ValueError, "WebSocket destination rejected"),
    ):
        if isinstance(exc, error_type):
            return description
    if isinstance(exc, OSError) and exc.errno is not None:
        return f"network error (errno {exc.errno})"
    return type(exc).__name__
