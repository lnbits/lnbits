import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from lnbits.core.models.extensions import ExtensionPermission
from lnbits.core.models.users import Account
from lnbits.core.services.extensions import WasmInvocationCapacityError
from lnbits.core.wasm_ext.api import inbound_websockets as inbound
from lnbits.core.wasm_ext.api import outbound_websockets as outbound
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.internal_websockets import InternalWebsocket
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.config import parse_wasm_extension_config
from tests.helpers import make_installable_extension

PERMISSION = "websocket.connect_internal"
OPEN = "websocket.open_internal"
REQUEST = {"extensionId": "relay", "name": "merchant"}
GRANT = ExtensionPermission(id=PERMISSION, policies=[{"id": "relay"}])
LISTEN = ExtensionPermission(id="websocket.listen")
clients = inbound.inbound_websockets
sockets = outbound.outbound_websockets


def manifest(ext="shop", targets=("relay", "other")):
    caller = ext == "shop"
    grant = ExtensionPermission(id=PERMISSION, policies=[{"id": t} for t in targets])
    return {
        "id": ext,
        "name": ext,
        "short_description": "Test",
        "version": "1",
        "extension_type": "wasm",
        "wasm": {
            "module": "test.wasm",
            "exports": [{"name": "handle", "visibility": "event"}],
        },
        "events": {"onWebSocket" if caller else "onWebSocketClient": "handle"},
        "permissions": [(grant if caller else LISTEN).model_dump()],
    }


def host(user: str | None = "alice", context="user", extension="shop", grants=(GRANT,)):
    return ExtensionAPIHost(
        ExtensionHostAPI(
            extension,
            grants,
            user_id=user,
            context=context,
            owner_id=None if user else f"extension:{extension}",
        )
    )


@pytest.fixture
async def peers(mocker, settings):
    settings.lnbits_running = True
    settings.lnbits_extensions_deactivate_all = False
    settings.lnbits_admin_users = ["alice", "bob"]
    installed, registry = {}, {}
    for ext, grant in [("shop", GRANT), ("relay", LISTEN), ("other", LISTEN)]:
        installed[ext] = make_installable_extension(ext, admin_only=True)
        installed[ext].permissions = [grant]
        registry[ext] = SimpleNamespace(
            config=parse_wasm_extension_config(ext, manifest(ext)),
            session_id=uuid4().hex,
        )
    for module in (outbound, inbound):
        mocker.patch.object(
            module, "get_installed_extension", side_effect=installed.get
        )
    mocker.patch.object(
        outbound.core_app_extra.wasm_extension_registry, "get", side_effect=registry.get
    )
    mocker.patch.object(
        outbound, "get_account", side_effect=lambda uid: Account(id=uid)
    )
    enabled = SimpleNamespace(active=True, admin_access_granted=False)
    mocker.patch.object(outbound, "get_user_extension", return_value=enabled)
    network = mocker.patch.object(outbound, "safe_websocket")
    events = asyncio.Queue()

    async def dispatch(ext, handler, event, **options):
        if options["on_admitted"]:
            options["on_admitted"]()
        events.put_nowait((ext, event, options))
        return {"accept": True}

    invoke_mock = mocker.patch.object(
        invoke, "invoke_wasm_extension_export", side_effect=dispatch
    )
    yield SimpleNamespace(
        installed=installed,
        registry=registry,
        enabled=enabled,
        invoke=invoke_mock,
        dispatch=dispatch,
        events=events,
    )
    await sockets.stop()
    assert not sockets.connections and not clients.connections
    network.assert_not_called()


async def take(peers, ext, event_type):
    actual, event, options = await asyncio.wait_for(peers.events.get(), 2)
    assert (actual, event["type"]) == (ext, event_type)
    assert "access_token" not in options
    if ext == "relay":
        assert event["internalExtensionId"] == "shop"
        assert options["owner_id"] == "extension:relay" and "user" not in options
    return event, options


def test_only_declared_admin_targets_are_grantable():
    shop = make_installable_extension("shop", admin_only=True)
    assert validate_wasm_extension_permissions(shop, [GRANT], manifest()) == [GRANT]
    with pytest.raises(ValueError, match="admin-only"):
        validate_wasm_extension_permissions(
            make_installable_extension("shop"), [GRANT], manifest()
        )
    for policies in [
        [{"id": "extra"}],
        ["relay"],
        [{"id": "*"}],
        [{"id": "relay", "admin": True}],
        [{"id": "relay"}] * 2,
    ]:
        with pytest.raises(ValueError):
            validate_wasm_extension_permissions(
                shop,
                [ExtensionPermission(id=PERMISSION, policies=policies)],
                manifest(),
                allow_admin_policy_overrides=True,
            )
    for targets in [[], ["shop"], ["relay", "relay"], ["*"]]:
        with pytest.raises(ValueError):
            validate_wasm_extension_permissions(shop, [], manifest(targets=targets))
    with pytest.raises(ValueError, match="onWebSocket"):
        parse_wasm_extension_config("shop", {**manifest(), "events": {}})


@pytest.mark.anyio
@pytest.mark.parametrize(
    "user,context",
    [
        ("alice", "user"),
        ("alice", "schedule"),
        ("alice", "websocket"),
        (None, "admin"),
        (None, "websocket"),
        (None, "schedule"),
    ],
)
async def test_round_trip_and_identity(peers, user, context):
    api = host(user, context)
    opened = await api.invoke("websocket-open-internal", REQUEST)
    cid = opened["connectionId"]
    assert cid and opened["error"] is None
    task = sockets.connections[cid].task
    for text in ['{"internalExtensionId":"other"}', "second"]:
        await api.invoke("websocket.send", {"connectionId": cid, "text": text})
    admission, options = await take(peers, "relay", "connect")
    assert options["context"] == "websocket-handshake" and admission["token"] is None
    connected, _ = await take(peers, "relay", "connected")
    assert connected["internalSessionId"]
    client = admission["connectionId"]
    assert client != cid and connected["connectionId"] == client
    assert (await take(peers, "relay", "message"))[0][
        "text"
    ] == '{"internalExtensionId":"other"}'
    assert (await take(peers, "relay", "message"))[0]["text"] == "second"
    receiver = host(None, "websocket", "relay", [LISTEN])
    await receiver.invoke(
        "websocket.send_client", {"connectionId": client, "text": "reply"}
    )
    result, options = await take(peers, "shop", "message")
    assert result == {"type": "message", "text": "reply", "connectionId": cid}
    assert (options["user"].id if options["user"] else None) == user
    assert options["owner_id"] == (None if user else "extension:shop")
    with pytest.raises(ValueError, match="Unknown"):
        await host("bob").invoke("websocket.close", {"connectionId": cid})
    with pytest.raises(ValueError, match="Unknown"):
        await clients.send("other", client, "wrong target")
    await receiver.invoke("websocket.close_client", {"connectionId": client})
    await asyncio.wait_for(task, 2)
    assert (await take(peers, "relay", "closed"))[0]["code"] == 1000
    assert (await take(peers, "shop", "closed"))[0]["code"] == 1000


@pytest.mark.anyio
async def test_grants_and_contexts(peers):
    for context in ["public", "websocket-handshake", "event"]:
        with pytest.raises(PermissionError):
            await host(None, context).invoke(OPEN, REQUEST)
    for grants in [[], ["websocket.connect"], [ExtensionPermission(id=PERMISSION)]]:
        result = await host(grants=grants).invoke(OPEN, REQUEST)
        assert result == {"connectionId": None, "error": "unauthorized"}
    with pytest.raises(ValidationError):
        await host().invoke(OPEN, {**REQUEST, "internalExtensionId": "other"})
    with pytest.raises(PermissionError):
        await host().invoke("websocket.open", {"url": "wss://example.org"})
    peers.registry["shop"].config.permissions = []
    assert (await host().invoke(OPEN, REQUEST))["error"] == "unauthorized"
    assert not clients.connections


@pytest.mark.anyio
async def test_concurrent_named_open_quota_and_revocation(peers):
    shop = peers.installed["shop"]
    shop.wasm_runtime_limits = {"wasm_runtime_max_websockets_per_user": 1}
    peers.installed["relay"].wasm_runtime_limits = {
        "wasm_runtime_max_websockets_per_user": 2
    }
    first, again, other = await asyncio.gather(
        host().invoke(OPEN, REQUEST),
        host(context="schedule").invoke(OPEN, REQUEST),
        host("bob").invoke(OPEN, REQUEST),
    )
    assert first == again and first != other
    assert len(clients.connections) == len(sockets.connections) == 2
    for api in [host(), host(None, "schedule")]:
        assert (await api.invoke(OPEN, {"extensionId": "relay"}))["error"] == "limit"
    grant = ExtensionPermission(id=PERMISSION, policies=[{"id": "other"}])
    shop.permissions = [grant]
    new = await host(grants=[grant]).invoke(OPEN, {**REQUEST, "extensionId": "other"})
    assert new["error"] == "conflict"
    with pytest.raises(PermissionError):
        await host().invoke("websocket.send", {**first, "text": "blocked"})
    await sockets.apply_permissions(shop)
    assert not sockets.connections and not clients.connections
    assert await host(grants=[]).invoke("websocket.close", first) == {"closed": False}


@pytest.mark.anyio
async def test_switch_from_stale_external_id_after_restart(peers):
    stale = {"connectionId": uuid4().hex}
    api = host()
    assert await api.invoke("websocket.close", stale) == {"closed": False}
    with pytest.raises(PermissionError):
        await api.invoke("websocket.send", {**stale, "text": "blocked"})
    active = await api.invoke(OPEN, REQUEST)
    await take(peers, "relay", "connect")
    await take(peers, "relay", "connected")
    with pytest.raises(PermissionError):
        await host(grants=[]).invoke("websocket.close", active)
    assert await api.invoke("websocket.close", active) == {"closed": True}


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["reject", "exception", "timeout"])
async def test_failed_admission_closes_without_forwarding(peers, failure):
    if failure == "reject":
        peers.invoke.side_effect = lambda ext, *args, **kwargs: {
            "accept": ext != "relay"
        }
    else:
        peers.invoke.side_effect = [
            TimeoutError() if failure == "timeout" else RuntimeError("sensitive"),
            {},
        ]
    opened = await host().invoke(OPEN, REQUEST)
    task = sockets.connections[opened["connectionId"]].task
    await asyncio.wait_for(task, 2)
    notice = peers.invoke.await_args.args[2]
    assert notice["type"] == "closed" and "sensitive" not in notice["reason"]
    assert notice["code"] == (1008 if failure == "reject" else 1011)
    assert peers.invoke.await_count == 2


@pytest.mark.anyio
async def test_busy_handshake_bounded_queue_and_cancel(peers):
    busy = asyncio.Event()
    entered = asyncio.Event()

    async def dispatch(ext, handler, event, **options):
        if not busy.is_set():
            entered.set()
            error = WasmInvocationCapacityError("busy")
            error.capacity_changed = busy
            raise error
        return await peers.dispatch(ext, handler, event, **options)

    peers.invoke.side_effect = dispatch
    api = host()
    opened = await api.invoke(OPEN, REQUEST)
    await asyncio.wait_for(entered.wait(), 2)
    conn = sockets.connections[opened["connectionId"]]
    assert isinstance(conn.socket, InternalWebsocket)
    for i in range(conn.socket.requests.maxsize):
        await api.invoke("websocket.send", {**opened, "text": str(i)})
    busy.set()
    await take(peers, "relay", "connect")
    await take(peers, "relay", "connected")
    assert (await take(peers, "relay", "message"))[0]["text"] == "0"
    await sockets.stop("shop", "alice")
    assert not clients.connections and not sockets.connections


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["target", "caller", "upgrade", "shutdown"])
async def test_teardown(peers, action):
    api = host()
    opened = await api.invoke(OPEN, REQUEST)
    task = sockets.connections[opened["connectionId"]].task
    await take(peers, "relay", "connect")
    await take(peers, "relay", "connected")
    if action == "target":
        peers.installed["relay"].active = False
        await clients.stop("relay")
        assert (await api.invoke(OPEN, REQUEST))["error"] == "unavailable"
    elif action == "caller":
        peers.enabled.active = False
        await sockets.stop("shop", "alice")
    elif action == "upgrade":
        peers.registry["relay"].session_id = uuid4().hex
        with pytest.raises(PermissionError):
            await api.invoke("websocket.send", {**opened, "text": "blocked"})
        await clients.stop("relay")
    else:
        outbound.settings.lnbits_running = False
        await clients.stop()
        await sockets.stop()
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
    assert not clients.connections and not sockets.connections


@pytest.mark.anyio
async def test_slow_client_closes_on_overflow_and_can_reconnect(peers):
    api = host()
    opened = await api.invoke(OPEN, REQUEST)
    cid = opened["connectionId"]
    conn = sockets.connections[cid]
    assert isinstance(conn.socket, InternalWebsocket)
    await take(peers, "relay", "connect")
    connected, _ = await take(peers, "relay", "connected")
    receiver = host(None, "websocket", "relay", [LISTEN])
    frame = {"connectionId": connected["connectionId"], "text": "reply"}
    blocked, resume = asyncio.Event(), asyncio.Event()

    async def dispatch(ext, handler, event, **options):
        if ext == "shop" and event["type"] == "message":
            blocked.set()
            await resume.wait()
            return {}
        return await peers.dispatch(ext, handler, event, **options)

    peers.invoke.side_effect = dispatch
    await receiver.invoke("websocket.send_client", frame)
    await asyncio.wait_for(blocked.wait(), 2)
    for _ in range(conn.socket.replies.maxsize):
        assert (await receiver.invoke("websocket.send_client", frame))["sent"]
    assert not (await receiver.invoke("websocket.send_client", frame))["sent"]
    resume.set()
    await asyncio.wait_for(conn.task, 2)
    await take(peers, "relay", "closed")
    assert (await take(peers, "shop", "closed"))[0]["code"] == 1013
    assert (await api.invoke(OPEN, REQUEST))["connectionId"] != cid


@pytest.mark.anyio
async def test_target_stop_before_admission(peers):
    opened = await host().invoke(OPEN, REQUEST)
    conn = sockets.connections[opened["connectionId"]]
    await clients.stop("relay")
    await asyncio.wait_for(conn.task, 2)
    assert (await take(peers, "shop", "closed"))[0]["code"] == 1008


@pytest.mark.anyio
async def test_restoring_listen_rotates_session_without_reinstall(peers):
    async def connect(name):
        opened = await host().invoke(OPEN, {**REQUEST, "name": name})
        await take(peers, "relay", "connect")
        event, _ = await take(peers, "relay", "connected")
        return event["internalSessionId"], sockets.connections[opened["connectionId"]]

    before, first = await connect("one")
    same, second = await connect("two")
    assert before == same
    peers.installed["relay"].permissions = []
    await clients.stop("relay")
    await asyncio.wait_for(asyncio.gather(first.task, second.task), 2)
    for _ in range(2):
        await take(peers, "shop", "closed")
    peers.installed["relay"].permissions = [LISTEN]
    after, _ = await connect("one")
    assert before != after
