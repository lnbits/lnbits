import asyncio
import json
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import nostr_sdk as sdk
import pytest
from wasmtime import Config, Engine, Store, component

from lnbits.core.models.extensions import ExtensionPermission, WasmInvocation
from lnbits.core.services import extensions
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.api.registry import get_extension_api_method
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.client import nostr
from lnbits.core.wasm_ext.wasm.host import add_extension_host_imports
from lnbits.helpers import sha256s
from lnbits.utils import safe_http
from tests.helpers import make_installable_extension
from tests.unit.test_safe_http import resolve
from tests.unit.test_wasm_extension_permissions import _wasm_config

pytestmark = pytest.mark.anyio
METHOD = "nostr.publish_event"
GRANT = "nostr.publish"
RELAY = "wss://relay.example"


def host(
    user: str | None = "alice",
    context="user",
    extension="demo",
    grants=(GRANT,),
    **kwargs,
):
    return ExtensionAPIHost(
        ExtensionHostAPI(extension, grants, user_id=user, context=context, **kwargs)
    )


def signed(kind=1, content="private test payload"):
    return sdk.EventBuilder(sdk.Kind(kind), content).sign_with_keys(sdk.Keys.generate())


@pytest.fixture
async def peer(monkeypatch, settings):
    settings.lnbits_running = True
    monkeypatch.setattr(nostr, "_publications", {})
    monkeypatch.setattr(nostr, "_slots", asyncio.Semaphore(16))
    dns = resolve(monkeypatch, ["93.184.216.34"])
    event = signed()
    payload = {"eventJson": event.as_json(), "relays": [RELAY]}
    event_id = event.id().to_hex()
    connection = AsyncMock()
    socket = connection.__aenter__.return_value
    socket.transport = Mock()
    socket.recv.return_value = json.dumps(["OK", event_id, True, "peer secret"])
    connect = Mock(return_value=connection)
    monkeypatch.setattr(safe_http, "_NoRedirectConnect", connect)
    return SimpleNamespace(
        dns=dns,
        connect=connect,
        connection=connection,
        socket=socket,
        event_id=event_id,
        payload=payload,
    )


def test_permission_and_sdk_contract():
    extension = make_installable_extension("demo")
    config = _wasm_config("demo", [{"id": GRANT}])
    grant = ExtensionPermission(id=GRANT)
    assert not extension.is_admin_only
    with pytest.raises(ValueError, match="approval"):
        validate_wasm_extension_permissions(extension, None, config)
    assert validate_wasm_extension_permissions(extension, [grant], config) == [grant]
    method = get_extension_api_method(METHOD)
    assert method.required_permission == GRANT and method.require_auth
    generate = run_path(
        str(Path(__file__).parents[2] / "tools/codegen/extension_sdk_typescript.py")
    )["generate_typescript_sdk"]
    types = generate(method_ids=[METHOD])
    assert (
        "publishEvent(input: NostrPublishRequest): Promise<NostrPublishResponse>"
        in types
    )
    assert "eventJson: string" in types and "relays: string[]" in types
    assert "eventId: string" in types and "results: NostrRelayResult[]" in types
    assert 'status: "accepted" | "rejected" | "timeout" | "error"' in types
    assert "privateKey" not in types


@pytest.mark.parametrize("kind", [0, 1, 1059, 22242, 30023, 65535])
async def test_only_one_verified_event_is_sent(peer, kind):
    event = signed(kind, '雪 "quoted"')
    event_id = event.id().to_hex()
    peer.socket.recv.side_effect = [
        '["NOTICE","ignore"]',
        json.dumps(["OK", event_id, True, "peer secret"]),
    ]
    publish = host().import_object()["lnbits:extension/nostr"]["publishEvent"]
    result = await publish(
        {
            "eventJson": event.as_json(),
            "relays": [RELAY, "wss://RELAY.example:443/", RELAY],
        }
    )
    assert result == {
        "eventId": event_id,
        "results": [{"relay": RELAY, "status": "accepted"}],
    }
    peer.connect.assert_called_once()
    options = peer.connect.call_args.kwargs
    assert options["host"] == "93.184.216.34" and options["proxy"] is None
    assert options["logger"].disabled and options["max_size"] == 4096
    peer.socket.send.assert_awaited_once()
    assert json.loads(peer.socket.send.await_args.args[0]) == [
        "EVENT",
        json.loads(event.as_json()),
    ]
    peer.connection.__aexit__.assert_awaited_once()


async def test_permissions_are_independent(peer):
    for grants in [[], ["websocket.publish", "websocket.connect"]]:
        api = host(grants=grants)
        assert await api.invoke(
            "nostr.verify_event", {"eventJson": peer.payload["eventJson"]}
        ) == {"valid": True}
        with pytest.raises(PermissionError, match=GRANT):
            await api.invoke("publish-event", peer.payload)
    with pytest.raises(PermissionError, match="websocket.connect"):
        await host().invoke("websocket.open", {"url": RELAY})
    with pytest.raises(PermissionError, match="websocket.publish"):
        await host().invoke("websocket.publish", {"itemId": "x", "dataJson": "{}"})
    peer.dns.assert_not_awaited()


@pytest.mark.parametrize(
    "context,user,owner",
    [
        ("user", None, None),
        ("public", None, None),
        ("event", None, sha256s("alice")),
        ("schedule", None, "extension:other"),
        ("admin", None, "extension:demo"),
        ("websocket", "alice", None),
        ("websocket-handshake", None, "extension:demo"),
    ],
)
async def test_forbidden_contexts(peer, context, user, owner):
    with pytest.raises(PermissionError):
        await host(user, context, owner_id=owner).invoke(METHOD, peer.payload)
    peer.dns.assert_not_awaited()


@pytest.fixture
def invoice(monkeypatch):
    invocation = WasmInvocation(
        id="test-invoice",
        extension_id="demo",
        export_name="paid",
        trigger_type="event",
        event_type="invoice_paid",
        wallet_id="wallet",
        user_id=sha256s("alice"),
    )
    monkeypatch.setitem(
        extensions._wasm_invocation_handles,
        invocation.id,
        extensions.WasmInvocationHandle(invocation),
    )
    return invocation


async def test_invoice_requires_trusted_trigger_and_owner(peer, invoice):
    api = host(None, "event", owner_id=invoice.user_id, invocation_id=invoice.id)
    result = await api.invoke(METHOD, peer.payload)
    assert result["results"][0]["status"] == "accepted"
    for field in ("trigger_type", "event_type", "wallet_id", "user_id", "extension_id"):
        original = getattr(invoice, field)
        setattr(invoice, field, "" if field == "wallet_id" else "other")
        with pytest.raises(PermissionError):
            await api.invoke(METHOD, peer.payload)
        setattr(invoice, field, original)
    peer.connect.assert_called_once()


async def test_rate_limits_share_owners_and_expire(peer, monkeypatch, invoice):
    monkeypatch.setattr(nostr, "USER_LIMIT", 2)
    monkeypatch.setattr(nostr, "EXTENSION_LIMIT", 3)
    now = nostr.time.monotonic()
    monkeypatch.setattr(nostr, "time", SimpleNamespace(monotonic=lambda: now))
    await host().invoke(METHOD, peer.payload)
    await host(
        None, "event", owner_id=invoice.user_id, invocation_id=invoice.id
    ).invoke(METHOD, peer.payload)
    with pytest.raises(PermissionError, match="rate limit"):
        await host("alice", "schedule", extension="other").invoke(METHOD, peer.payload)
    await host("bob", "schedule").invoke(METHOD, peer.payload)
    shared = host(None, "schedule", owner_id="extension:demo")
    with pytest.raises(PermissionError, match="rate limit"):
        await shared.invoke(METHOD, peer.payload)
    assert peer.connect.call_count == 3
    now += 60
    await shared.invoke(METHOD, peer.payload)
    await host().invoke(METHOD, peer.payload)


async def test_invalid_input_never_reaches_network_or_errors(peer):
    event = json.loads(peer.payload["eventJson"])
    invalid = ["private test payload", "[]", "{}", json.dumps({**event, "sig": None})]
    for change in (
        {"id": "ab" * 32},
        {"sig": "00" * 64},
        {"content": "tampered"},
        {"privateKey": "secret"},
    ):
        invalid.append(json.dumps({**event, **change}))
    api = host()
    for payload in [
        *({**peer.payload, "eventJson": value} for value in invalid),
        {**peer.payload, "privateKey": "secret"},
        {**peer.payload, "relays": []},
        {**peer.payload, "relays": [f"wss://r{i}.example" for i in range(11)]},
    ]:
        with pytest.raises(ValueError) as exc:
            await api.invoke(METHOD, payload)
        assert "secret" not in str(exc.value) and "private test payload" not in str(
            exc.value
        )
    peer.dns.assert_not_awaited()


async def test_utf8_event_size(peer):
    event_json = signed(content="雪").as_json()
    peer.socket.recv.return_value = json.dumps(
        ["OK", json.loads(event_json)["id"], True, ""]
    )
    padded = event_json.ljust(len(event_json) + 65536 - len(event_json.encode()))
    api = host()
    result = await api.invoke(METHOD, {**peer.payload, "eventJson": padded})
    assert result["results"][0]["status"] == "accepted"
    with pytest.raises(ValueError, match="64 KiB"):
        await api.invoke(METHOD, {**peer.payload, "eventJson": padded + " "})
    peer.connect.assert_called_once()


@pytest.mark.parametrize(
    "relay",
    [
        "https://relay.example",
        "ws://relay.example",
        "wss://localhost",
        "wss://127.0.0.1",
        "wss://[::1]",
        "wss://10.1.1.1",
        "wss://169.254.169.254",
        "wss://user:secret@relay.example",
        "wss://relay.example#secret",
        "wss://relay.example:0",
    ],
)
async def test_unsafe_urls_rejected_before_publication(peer, relay):
    with pytest.raises(ValueError, match="public wss") as exc:
        await host().invoke(METHOD, {**peer.payload, "relays": [RELAY, relay]})
    assert "secret" not in str(exc.value)
    peer.dns.assert_not_awaited()


async def test_mixed_private_dns_is_blocked(peer, monkeypatch):
    resolve(monkeypatch, ["93.184.216.34", "192.168.1.1"])
    result = await host().invoke(METHOD, peer.payload)
    assert result["results"] == [{"relay": RELAY, "status": "error"}]
    peer.connect.assert_not_called()


async def test_partial_failures_and_strict_acknowledgements(peer):
    relays = [f"wss://r{i}.example" for i in range(10)]
    responses = [
        ["OK", peer.event_id, True, ""],
        ["OK", peer.event_id, False, "peer secret"],
        ["OK", "wrong", True, ""],
        ["OK", peer.event_id, 1, ""],
        ["OK", peer.event_id, True],
        ["OK", peer.event_id, True, {}],
        b"binary",
        "invalid",
        TimeoutError(),
        OSError("peer secret"),
    ]
    connections = {}
    for url, ack in zip(relays, responses, strict=True):
        connection = connections[url] = AsyncMock()
        socket = connection.__aenter__.return_value
        if isinstance(ack, Exception):
            socket.send.side_effect = ack
        else:
            socket.recv.return_value = json.dumps(ack) if isinstance(ack, list) else ack
    peer.connect.side_effect = lambda url, **kw: connections[url]
    result = await host().invoke(
        METHOD, {**peer.payload, "relays": [*relays, relays[0]]}
    )
    assert [r["relay"] for r in result["results"]] == relays
    assert [r["status"] for r in result["results"]] == [
        "accepted",
        "rejected",
        *(["error"] * 6),
        "timeout",
        "error",
    ]
    assert "peer secret" not in str(result)
    for connection in connections.values():
        connection.__aexit__.assert_awaited_once()


async def test_shared_timeout_includes_waiting_for_slots(peer, monkeypatch):
    assert nostr.PUBLISH_TIMEOUT == 5
    monkeypatch.setattr(nostr, "PUBLISH_TIMEOUT", 0.2)
    peer.socket.recv.side_effect = asyncio.Event().wait
    relays = [f"wss://r{i}.example" for i in range(10)]
    result = await host().invoke(METHOD, {**peer.payload, "relays": relays})
    assert [r["status"] for r in result["results"]] == ["timeout"] * 10
    assert peer.connect.call_count == 4
    assert peer.connection.__aexit__.await_count == 4
    assert peer.socket.transport.abort.called


async def test_concurrent_calls_share_slots_and_drain_on_cancellation(peer):
    blocked = asyncio.Event()

    async def receive():
        if peer.socket.recv.await_count == 16:
            blocked.set()
        await asyncio.Event().wait()

    peer.socket.recv.side_effect = receive
    relays = [f"wss://r{i}.example" for i in range(10)]
    calls = [
        asyncio.create_task(host().invoke(METHOD, {**peer.payload, "relays": relays}))
        for _ in range(5)
    ]
    try:
        await asyncio.wait_for(blocked.wait(), 2)
        assert peer.connect.call_count == 16
    finally:
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
    assert peer.connection.__aexit__.await_count == 16
    assert all(call.cancelled() for call in calls)
    assert not nostr._slots.locked()


async def test_ack_survives_timeout_during_close(peer, monkeypatch):
    async def stall(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(nostr, "PUBLISH_TIMEOUT", 0.2)
    peer.connection.__aexit__.side_effect = stall
    result = await host().invoke(METHOD, peer.payload)
    assert result["results"][0]["status"] == "accepted"
    peer.socket.transport.abort.assert_called_once()


@pytest.mark.parametrize("stage", ["open", "receive", "close"])
async def test_stop_cancels_network_and_releases_slots(peer, invoice, mocker, stage):
    mocker.patch.object(extensions, "get_wasm_invocation", return_value=None)
    blocked = asyncio.Event()

    async def wait(*args):
        blocked.set()
        await asyncio.Event().wait()

    operation = {
        "open": peer.connection.__aenter__,
        "receive": peer.socket.recv,
        "close": peer.connection.__aexit__,
    }[stage]
    operation.side_effect = wait
    task = asyncio.create_task(
        host(invocation_id=invoice.id).invoke(METHOD, peer.payload)
    )
    async with asyncio.timeout(2):
        await blocked.wait()
        await extensions.stop_wasm_invocation(invoice.id)
        with pytest.raises(asyncio.CancelledError):
            await task
    if stage != "open":
        peer.connection.__aexit__.assert_awaited_once()
        assert peer.socket.transport.abort.called
    with pytest.raises(PermissionError, match="stopped"):
        await host(invocation_id=invoice.id).invoke(METHOD, peer.payload)


async def test_publish_component_import(peer):
    loop = asyncio.get_running_loop()
    api = host()

    def call():
        config = Config()
        config.wasm_component_model = True
        engine = Engine(config)
        store = Store(engine)
        linker = component.Linker(engine)
        add_extension_host_imports(linker, api, loop)
        compiled = component.Component(
            engine,
            """(component
          (import "lnbits:extension/nostr" (instance $nostr
            (type $req (record (field "event-json" string)
                               (field "relays" (list string))))
            (export "request" (type $request (eq $req)))
            (type $item (record (field "relay" string) (field "status" string)))
            (export "relay-result" (type $relay (eq $item)))
            (type $out (record (field "event-id" string)
                               (field "results" (list $relay))))
            (export "response" (type $response (eq $out)))
            (export "publish-event" (func (param "request" $request)
                                          (result $response)))))
          (alias export $nostr "request" (type $request))
          (alias export $nostr "relay-result" (type $relay))
          (alias export $nostr "response" (type $response))
          (export "request" (type $request))
          (export "relay-result" (type $relay))
          (export "response" (type $response))
          (alias export $nostr "publish-event" (func $publish))
          (core module $memory
            (memory (export "memory") 2)
            (global $heap (mut i32) (i32.const 16))
            (func (export "realloc") (param i32 i32 i32 i32) (result i32)
              global.get $heap
              global.get $heap local.get 3 i32.add i32.const 7 i32.add
              i32.const -8 i32.and global.set $heap))
          (core instance $mem (instantiate $memory))
          (alias core export $mem "memory" (core memory $bytes))
          (alias core export $mem "realloc" (core func $realloc))
          (core func $send (canon lower (func $publish)
            (memory $bytes) (realloc $realloc)))
          (core module $adapter
            (import "host" "send" (func $send (param i32 i32 i32 i32 i32)))
            (func (export "call") (param i32 i32 i32 i32) (result i32)
              local.get 0 local.get 1 local.get 2 local.get 3
              i32.const 0 call $send i32.const 0))
          (core instance $guest (instantiate $adapter
            (with "host" (instance (export "send" (func $send))))))
          (func (export "call") (param "request" $request) (result $response)
            (canon lift (core func $guest "call") (memory $bytes)
                        (realloc $realloc))))""",
        )
        publish = linker.instantiate(store, compiled).get_func(store, "call")
        assert publish
        request: Any = component.Record()
        setattr(request, "event-json", peer.payload["eventJson"])
        request.relays = [RELAY]
        result = publish(store, request)
        publish.post_return(store)
        assert getattr(result, "event-id") == peer.event_id
        assert [(r.relay, r.status) for r in result.results] == [(RELAY, "accepted")]

    await asyncio.to_thread(call)
