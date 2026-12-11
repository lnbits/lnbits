import asyncio
import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lnbits.core.models.extensions import ExtensionPermission
from lnbits.core.services.extensions import WasmInvocationCapacityError
from lnbits.core.views.websocket_api import extension_websocket_router
from lnbits.core.wasm_ext.api import inbound_websockets as ws
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.config import parse_wasm_extension_config
from lnbits.core.wasm_ext.wasm.loader import WasmExtension
from lnbits.utils.logger import InterceptHandler
from tests.helpers import make_installable_extension

GRANT = ExtensionPermission(id="websocket.listen")


def manifest():
    return {
        "id": "demo",
        "name": "Demo",
        "short_description": "Demo",
        "version": "1",
        "extension_type": "wasm",
        "wasm": {
            "module": "demo.wasm",
            "exports": [{"name": "client", "visibility": "event"}],
        },
        "events": {"onWebSocketClient": "client"},
        "permissions": [GRANT.model_dump()],
    }


class Client:
    def __init__(self, path):
        app = FastAPI()
        app.include_router(extension_websocket_router)
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.incoming.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(
            app(
                {"type": "websocket", "path": path, "headers": [], "query_string": b""},
                self.incoming.get,
                self.outgoing.put,
            )
        )

    async def frame(self):
        return await asyncio.wait_for(self.outgoing.get(), 2)

    async def disconnect(self):
        self.incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 2)


@pytest.fixture
def relay(mocker, settings):
    settings.lnbits_running = True
    settings.lnbits_extensions_deactivate_all = False
    installed = make_installable_extension("demo", admin_only=True)
    installed.permissions = [GRANT]
    mocker.patch.object(ws, "get_installed_extension", return_value=installed)
    config = parse_wasm_extension_config("demo", manifest())
    mocker.patch.object(
        ws.core_app_extra.wasm_extension_registry,
        "get",
        return_value=SimpleNamespace(config=config),
    )
    callback = mocker.patch.object(
        invoke, "invoke_wasm_extension_export", return_value={"accept": True}
    )
    return SimpleNamespace(callback=callback, installed=installed)


def test_listen_permission_and_event_export():
    with pytest.raises(ValueError, match="admin-only"):
        validate_wasm_extension_permissions(
            make_installable_extension("demo"), [GRANT], manifest()
        )
    assert validate_wasm_extension_permissions(
        make_installable_extension("demo", admin_only=True), [GRANT], manifest()
    ) == [GRANT]
    config = manifest()
    config["events"] = {}
    with pytest.raises(ValueError, match="onWebSocketClient"):
        parse_wasm_extension_config("demo", config)
    config["events"] = {"onWebSocketClient": "client"}
    config["wasm"]["exports"][0]["visibility"] = "public"
    with pytest.raises(ValueError, match="event export"):
        parse_wasm_extension_config("demo", config)


@pytest.mark.anyio
@pytest.mark.parametrize("decision", [{}, {"accept": False}, {"accept": "true"}])
async def test_guest_must_explicitly_accept_before_upgrade(relay, decision):
    relay.callback.return_value = decision
    client = Client("/api/v1/ext/demo/invalid")
    assert (await client.frame())["type"] == "websocket.close"
    await client.task
    relay.callback.assert_awaited_once()
    assert relay.callback.await_args.args[2]["token"] == "invalid"
    assert relay.callback.await_args.kwargs["context"] == "websocket-handshake"
    assert not ws.inbound_websockets.connections


@pytest.mark.anyio
async def test_client_lifecycle_and_targeted_reply(relay):
    public = Client("/api/v1/ext/demo")
    assert (await public.frame())["type"] == "websocket.accept"
    private = Client("/api/v1/ext/demo/secret-token")
    assert (await private.frame())["type"] == "websocket.accept"
    events = [call.args[2] for call in relay.callback.await_args_list]
    assert [(e["type"], e["token"]) for e in events] == [
        ("connect", None),
        ("connected", None),
        ("connect", "secret-token"),
        ("connected", "secret-token"),
    ]
    client_id = events[-1]["connectionId"]
    assert client_id != events[0]["connectionId"]
    api = ExtensionAPIHost(
        ExtensionHostAPI(
            "demo", [GRANT], context="websocket", owner_id="extension:demo"
        )
    )
    request = {"connectionId": client_id, "text": "reply"}

    async def reply(_ext, _handler, event, **_kwargs):
        if event["type"] == "message":
            await api.invoke(
                "websocket-send-client",
                {"connectionId": event["connectionId"], "text": "reply"},
            )
        return {}

    relay.callback.side_effect = reply
    private.incoming.put_nowait({"type": "websocket.receive", "text": "subscribe"})
    assert await private.frame() == {"type": "websocket.send", "text": "reply"}
    assert public.outgoing.empty()
    with pytest.raises(ValueError, match="Unknown"):
        await ws.inbound_websockets.send("other", client_id, "reply")
    user_api = ExtensionAPIHost(ExtensionHostAPI("demo", [GRANT], user_id="alice"))
    with pytest.raises(PermissionError):
        await user_api.invoke("websocket-send-client", request)
    await api.invoke("websocket-close-client", {"connectionId": client_id})
    assert (await private.frame())["type"] == "websocket.close"
    await private.disconnect()
    await public.disconnect()
    events = [
        call.args[2]
        for call in relay.callback.await_args_list
        if call.args[2]["connectionId"] == client_id
    ]
    assert [e["type"] for e in events] == ["connect", "connected", "message", "closed"]
    assert events[2]["text"] == "subscribe"
    assert all(
        call.kwargs["owner_id"] == "extension:demo"
        for call in relay.callback.await_args_list
    )
    assert not ws.inbound_websockets.connections


@pytest.mark.anyio
async def test_pending_handshake_counts_towards_quota_and_revocation(relay):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def authorize(*args, **kwargs):
        entered.set()
        await finish.wait()
        return {"accept": True}

    relay.callback.side_effect = authorize
    relay.installed.wasm_runtime_limits = {"wasm_runtime_max_websockets_per_user": 1}
    pending = Client("/api/v1/ext/demo")
    await asyncio.wait_for(entered.wait(), 2)
    extra = Client("/api/v1/ext/demo")
    assert (await extra.frame())["code"] == 1013
    await extra.task
    relay.installed.permissions = []
    await ws.inbound_websockets.stop("demo")
    assert (await pending.frame())["type"] == "websocket.close"
    finish.set()
    await pending.task
    denied = Client("/api/v1/ext/demo")
    assert (await denied.frame())["code"] == 1008
    await denied.task
    relay.callback.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("revoke", [False, True])
async def test_send_timeout_allows_client_cleanup(relay, mocker, revoke):
    client = Client("/api/v1/ext/demo")
    assert (await client.frame())["type"] == "websocket.accept"
    conn = next(iter(ws.inbound_websockets.connections.values()))
    started = asyncio.Event()

    async def pending_send(_text):
        started.set()
        await asyncio.Event().wait()

    mocker.patch.object(conn.websocket, "send_text", side_effect=pending_send)
    mocker.patch.object(ws, "WEBSOCKET_SEND_TIMEOUT_SECONDS", 0)
    async with asyncio.timeout(2):
        send = asyncio.create_task(ws.inbound_websockets.send("demo", conn.id, "reply"))
        await started.wait()
        if revoke:
            await ws.inbound_websockets.stop("demo")
        with pytest.raises(ValueError, match="send timed out"):
            await send
    assert (await client.frame())["code"] == (1008 if revoke else 1011)
    await client.disconnect()
    assert client.outgoing.empty()
    assert not ws.inbound_websockets.connections


@pytest.mark.anyio
async def test_revocation_releases_client_waiting_for_callback_capacity(relay):
    busy = asyncio.Event()

    async def dispatch(_ext, _handler, event, **_kwargs):
        if event["type"] == "message":
            busy.set()
            raise WasmInvocationCapacityError("busy")
        return {"accept": True}

    relay.callback.side_effect = dispatch
    client = Client("/api/v1/ext/demo")
    assert (await client.frame())["type"] == "websocket.accept"
    client.incoming.put_nowait({"type": "websocket.receive", "text": "subscribe"})
    await asyncio.wait_for(busy.wait(), 2)
    await ws.inbound_websockets.stop("demo")
    assert (await client.frame())["code"] == 1008
    await asyncio.wait_for(client.task, 2)
    assert not ws.inbound_websockets.connections
    assert relay.callback.await_count == 3


@pytest.mark.anyio
async def test_binary_frame_closes_only_its_client(relay):
    client = Client("/api/v1/ext/demo")
    assert (await client.frame())["type"] == "websocket.accept"
    client.incoming.put_nowait({"type": "websocket.receive", "bytes": b"x"})
    assert (await client.frame())["code"] == 1003
    await client.task
    assert relay.callback.await_args.args[2]["type"] == "closed"


def test_handshake_can_only_read_granted_storage():
    host = ExtensionHostAPI(
        "demo",
        ["ext.storage.read", "ext.storage.write", GRANT],
        context="websocket-handshake",
        owner_id="extension:demo",
    )
    assert host.has_authenticated_context()
    assert host.permissions == {"ext.storage.read"}


@pytest.mark.parametrize(
    ("name", "message", "expected"),
    [
        (
            "uvicorn.error",
            "WebSocket /api/v1/ext/demo/private-token [accepted]",
            "WebSocket /api/v1/ext/demo/[redacted] [accepted]",
        ),
        (
            "uvicorn.access",
            '"GET /api/v1/ext/demo/secret?key=value HTTP/1.1" 404',
            '"GET /api/v1/ext/demo/[redacted] HTTP/1.1" 404',
        ),
        (
            "uvicorn.access",
            '"GET /api/v1/ext/demo?token=secret HTTP/1.1" 404',
            '"GET /api/v1/ext/demo/[redacted] HTTP/1.1" 404',
        ),
        (
            "uvicorn.access",
            "WebSocket /api/v1/ext/ws/demo/room [accepted]",
            "WebSocket /api/v1/ext/ws/demo/room [accepted]",
        ),
    ],
)
def test_private_endpoint_is_redacted_in_access_logs(mocker, name, message, expected):
    log = mocker.patch("lnbits.utils.logger.logger.log")
    record = logging.LogRecord(name, logging.INFO, "", 1, "%s", (message,), None)
    InterceptHandler().emit(record)
    assert log.call_args.args[1] == expected


def document_manifest():
    config = manifest()
    config["wasm"]["exports"].append({"name": "info", "visibility": "public"})
    config["api_routes"] = [
        {
            "auth": "public",
            "method": "GET",
            "path": "/{token}",
            "export": "info",
            "ownerContext": "websocket-handshake",
            "response_media_type": "application/example+json",
        }
    ]
    return config


@pytest.mark.parametrize(
    "overrides",
    [
        {"method": "POST"},
        {"path": "/unrelated"},
        {"auth": "user"},
        {"response_media_type": "text/html"},
        {"export": "client"},
    ],
)
def test_listener_document_rejects_invalid_route_options(overrides):
    config = document_manifest()
    config["api_routes"][0].update(overrides)
    with pytest.raises(ValueError):
        parse_wasm_extension_config("demo", config)


def test_listener_document_uses_path_credential_and_requires_live_grant(
    relay, mocker, tmp_path
):
    from lnbits.core.wasm_ext.routes.api import register_wasm_extension_api_routes

    config = parse_wasm_extension_config("demo", document_manifest())
    extension = WasmExtension(
        id=config.id,
        name=config.name,
        version=config.version,
        root_path=tmp_path,
        module_path=tmp_path / config.wasm.module,
        wit_path=None,
        world="demo",
        exports=config.wasm.exports,
        config=config,
    )
    app = FastAPI()
    register_wasm_extension_api_routes(app, extension)
    call = mocker.patch(
        "lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export",
        return_value={"body": {"name": "Demo"}},
    )
    client = TestClient(app)
    path = "/api/v1/ext/demo/{token}"
    response = client.get("/api/v1/ext/demo/credential?token=other")
    assert response.status_code == 200 and response.json() == {"name": "Demo"}
    assert response.headers["content-type"] == "application/example+json"
    assert call.await_args.args[2] == {"token": "credential"}
    assert call.await_args.kwargs["context"] == "websocket-handshake"
    assert call.await_args.kwargs["owner_id"] == "extension:demo"
    assert call.await_args.kwargs["path"] == path
    content = app.openapi()["paths"][path]["get"]["responses"]["200"]["content"]
    assert set(content) == {"application/example+json"}

    call.return_value = {}
    assert client.get("/api/v1/ext/demo/invalid").status_code == 404
    relay.installed.permissions = []
    call.reset_mock()
    assert client.get("/api/v1/ext/demo/credential").status_code == 403
    call.assert_not_awaited()
