from __future__ import annotations

from typing import TYPE_CHECKING

from .inbound_websockets import inbound_websockets
from .internal_websockets import InternalOpenError, InternalQueueFullError
from .models import (
    WebsocketCloseResponse,
    WebsocketConnectionId,
    WebsocketOpenInternalRequest,
    WebsocketOpenInternalResponse,
    WebsocketOpenRequest,
    WebsocketPublishRequest,
    WebsocketPublishResponse,
    WebsocketSendRequest,
)
from .outbound_websockets import outbound_websockets
from .registry import extension_api_method
from .websockets import scoped_websocket_item_id, wasm_extension_websocket_hub

if TYPE_CHECKING:
    from .host import ExtensionHostAPI


class ExtensionWebsocketAPI:
    def __init__(self, api: ExtensionHostAPI) -> None:
        self.api = api

    @extension_api_method(
        method_id="websocket.open",
        namespace="websocket",
        name="Open outbound WebSocket",
        host_name="websocket_open",
        sdk_name="open",
        description="Open an owner-scoped WSS connection or reuse a named connection.",
        required_permission="websocket.connect",
    )
    async def open(self, request: WebsocketOpenRequest) -> WebsocketConnectionId:
        connection_id = await outbound_websockets.open(
            self.api.extension_id, self._outbound_user(), request.url, request.name
        )
        return WebsocketConnectionId(connection_id=connection_id)

    @extension_api_method(
        method_id="websocket.open_internal",
        namespace="websocket",
        name="Open internal WebSocket",
        host_name="websocket_open_internal",
        sdk_name="openInternal",
        description="Connect to an approved websocket.connect_internal target.",
    )
    async def open_internal(
        self, request: WebsocketOpenInternalRequest
    ) -> WebsocketOpenInternalResponse:
        user = self._outbound_user()
        # A trap would abort the whole scheduled job, including unrelated
        # connections. Report expected permission and availability errors as data.
        try:
            self._require_internal_target(request.extension_id)
            connection_id = await outbound_websockets.open_internal(
                self.api.extension_id, user, request.extension_id, request.name
            )
        except PermissionError:
            return WebsocketOpenInternalResponse(error="unauthorized")
        except InternalOpenError as exc:
            return WebsocketOpenInternalResponse(error=str(exc))
        return WebsocketOpenInternalResponse(connection_id=connection_id)

    @extension_api_method(
        method_id="websocket.send",
        namespace="websocket",
        name="Send WebSocket text",
        host_name="websocket_send",
        sdk_name="send",
        description="Send text on an owned outbound connection.",
    )
    async def send(self, request: WebsocketSendRequest) -> WebsocketPublishResponse:
        self._require_connection_permission(request.connection_id)
        await outbound_websockets.send(
            self.api.extension_id,
            self._outbound_user(),
            request.connection_id,
            request.text,
        )
        return WebsocketPublishResponse()

    @extension_api_method(
        method_id="websocket.close",
        namespace="websocket",
        name="Close outbound WebSocket",
        host_name="websocket_close",
        sdk_name="close",
        description="Close an owned outbound connection.",
    )
    async def close(self, request: WebsocketConnectionId) -> WebsocketCloseResponse:
        user = self._outbound_user()
        # Persisted internal IDs can outlive a process or a revoked grant.
        # Nothing needs to be opened or authorized to discard a stale ID.
        if (
            request.connection_id.startswith("internal-")
            and request.connection_id not in outbound_websockets.connections
        ):
            return WebsocketCloseResponse(closed=False)
        self._require_connection_permission(request.connection_id)
        await outbound_websockets.close(
            self.api.extension_id, user, request.connection_id
        )
        return WebsocketCloseResponse()

    @extension_api_method(
        method_id="websocket.send_client",
        namespace="websocket",
        name="Send text to a WebSocket client",
        host_name="websocket_send_client",
        sdk_name="sendClient",
        description="Send text to one accepted client of this extension.",
        required_permission="websocket.listen",
    )
    async def send_client(
        self, request: WebsocketSendRequest
    ) -> WebsocketPublishResponse:
        self._require_extension_socket_owner()
        try:
            await inbound_websockets.send(
                self.api.extension_id, request.connection_id, request.text
            )
        except InternalQueueFullError:
            # A slow internal client should not trap a shared upstream callback.
            return WebsocketPublishResponse(sent=False)
        return WebsocketPublishResponse()

    @extension_api_method(
        method_id="websocket.close_client",
        namespace="websocket",
        name="Close a WebSocket client",
        host_name="websocket_close_client",
        sdk_name="closeClient",
        description="Close one accepted client of this extension.",
        required_permission="websocket.listen",
    )
    async def close_client(
        self, request: WebsocketConnectionId
    ) -> WebsocketCloseResponse:
        self._require_extension_socket_owner()
        await inbound_websockets.close(self.api.extension_id, request.connection_id)
        return WebsocketCloseResponse()

    @extension_api_method(
        method_id="websocket.publish",
        namespace="websocket",
        name="Publish websocket message",
        host_name="websocket_publish",
        sdk_name="publish",
        description="Publish a JSON message on an extension-local websocket channel.",
        required_permission="websocket.publish",
        require_auth=False,
    )
    async def publish(
        self, request: WebsocketPublishRequest
    ) -> WebsocketPublishResponse:
        scoped_websocket_item_id(self.api.extension_id, request.item_id)
        await wasm_extension_websocket_hub.publish(
            self.api.extension_id,
            request.item_id,
            request.data_json,
            max_messages_per_second=self._publish_rate_limit(),
        )
        return WebsocketPublishResponse()

    def _require_connection_permission(self, connection_id: str) -> None:
        conn = outbound_websockets.connections.get(connection_id)
        if conn and conn.target_id:
            self._require_internal_target(conn.target_id)
        else:
            self.api.require_permission("websocket.connect")

    def _require_internal_target(self, target_id: str) -> None:
        permission = "websocket.connect_internal"
        self.api.require_permission(permission)
        if {"id": target_id} not in self.api.permission_policies.get(permission, []):
            raise PermissionError("Internal WebSocket target is not approved.")

    def _outbound_user(self) -> str | None:
        if self.api.context in {"user", "schedule", "websocket"} and self.api.user_id:
            return self.api.user_id
        self._require_extension_socket_owner()
        return None

    def _require_extension_socket_owner(self) -> None:
        if (
            self.api.context not in {"admin", "schedule", "websocket"}
            or self.api.owner_id != f"extension:{self.api.extension_id}"
        ):
            raise PermissionError("WebSockets require an authorized extension owner.")

    def _publish_rate_limit(self) -> int:
        policies = self.api.permission_policies.get("websocket.publish")
        if not isinstance(policies, list) or len(policies) != 1:
            raise PermissionError(
                "Websocket publishing requires a max messages per second policy."
            )
        policy = policies[0]
        if not isinstance(policy, dict):
            raise PermissionError(
                "Websocket publishing requires a max messages per second policy."
            )
        max_messages_per_second = policy.get("max_messages_per_second")
        if (
            isinstance(max_messages_per_second, bool)
            or not isinstance(max_messages_per_second, int)
            or max_messages_per_second <= 0
        ):
            raise PermissionError(
                "Websocket publishing requires a valid max messages per second policy."
            )
        return max_messages_per_second
