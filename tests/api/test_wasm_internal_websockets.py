import asyncio
import json
from uuid import uuid4

import pytest
from wasmtime import wat2wasm

from lnbits.core.crud.extensions import (
    create_installed_extension,
    delete_installed_extension,
    get_installed_extension,
)
from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import ExtensionPermission
from lnbits.core.wasm_ext.api.inbound_websockets import inbound_websockets
from lnbits.core.wasm_ext.api.outbound_websockets import outbound_websockets
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.loader import load_wasm_extension
from tests.helpers import make_installable_extension


@pytest.mark.anyio
async def test_internal_websocket_wasm_permissions(
    tmp_path, settings, http_client, superuser_token, user_headers_from, mocker
):
    settings.lnbits_wasm_extensions_path = str(tmp_path)
    settings.lnbits_extensions_deactivate_all = False
    shop, relay = [
        make_installable_extension("peer" + uuid4().hex[:8], admin_only=True)
        for _ in range(2)
    ]
    grant = {"id": "websocket.connect_internal", "policies": [{"id": relay.id}]}
    declared = {**grant, "policies": [{"id": relay.id}, {"id": "other"}]}
    registry = core_app_extra.wasm_extension_registry
    url = f"/api/v1/extension/{shop.id}/permissions"
    admin = {"Authorization": f"Bearer {superuser_token}"}
    try:
        for ext in (shop, relay):
            listen = {"id": "websocket.listen"}
            if ext is relay:
                ext.permissions = [ExtensionPermission.model_validate(listen)]
            directory = tmp_path / ext.id
            directory.mkdir()
            config = {
                "id": ext.id,
                "name": ext.name,
                "version": ext.version,
                "short_description": "Internal WebSocket test",
                "extension_type": "wasm",
                "permissions": [declared if ext is shop else listen],
                "wasm": {
                    "module": "peer.wasm",
                    "exports": [
                        {"name": name, "visibility": "event", "sync": True}
                        for name in ("open", "handle")
                    ],
                },
                "events": {
                    "onWebSocket" if ext is shop else "onWebSocketClient": "handle"
                },
            }
            (directory / "config.json").write_text(json.dumps(config))
            (directory / "peer.wasm").write_bytes(_component(relay.id))
            registry.register(load_wasm_extension(ext.id))
            await create_installed_extension(ext)
        denied = await http_client.put(
            url, headers=user_headers_from, json={"permissions": [grant]}
        )
        assert denied.status_code == 403
        extra = {**grant, "policies": [{"id": "undeclared"}]}
        assert (
            await http_client.put(url, headers=admin, json={"permissions": [extra]})
        ).status_code == 400
        response = await http_client.put(
            url, headers=admin, json={"permissions": [grant]}
        )
        assert response.status_code == 200, response.text
        approved = await get_installed_extension(shop.id)
        assert approved and approved.permissions[0].policies == grant["policies"]
        run = mocker.spy(invoke, "_invoke_wasm_extension_export_sync")
        result = await invoke.invoke_wasm_extension_export(
            shop.id,
            "open",
            {},
            context="schedule",
            owner_id=f"extension:{shop.id}",
            trigger_type="schedule",
        )
        assert result == {"accept": True}
        (connection,) = [
            c
            for c in outbound_websockets.connections.values()
            if c.extension_id == shop.id
        ]
        await outbound_websockets.send(shop.id, None, connection.id, "ping")
        async with asyncio.timeout(10):
            while len(run.call_args_list) < 4:
                await asyncio.sleep(0.01)
        calls = run.call_args_list[1:4]
        assert [c.args[2]["type"] for c in calls] == ["connect", "connected", "message"]
        for call in calls:
            assert call.args[0].id == relay.id
            assert call.args[2]["internalExtensionId"] == shop.id
            api = call.args[3]
            assert api.owner_id == f"extension:{relay.id}" and not api.user_id
            assert api.access_token is None
        revoked = await http_client.put(url, headers=admin, json={"permissions": []})
        assert revoked.status_code == 200
        assert connection.id not in outbound_websockets.connections
        assert not any(
            c.extension_id == relay.id for c in inbound_websockets.connections.values()
        )
        response = await http_client.get(url, headers=admin)
        assert response.json()["internal_websocket_targets"] == [relay.id, "other"]
    finally:
        await outbound_websockets.stop(shop.id)
        for ext in (shop, relay):
            registry.unregister(ext.id)
            await delete_installed_extension(ext_id=ext.id)


def _component(peer):
    # The caller traps unless the optional connection ID was returned.
    # The listening component accepts and consumes the queued text.
    return wat2wasm(f"""(component
      (import "lnbits:extension/host" (instance $host
        (type $req (record (field "extension-id" string)
          (field "name" (option string))))
        (export "request" (type $r (eq $req)))
        (type $res (record (field "connection-id" (option string))
          (field "error" (option string))))
        (export "response" (type $s (eq $res)))
        (export "websocket-open-internal" (func (param "request" $r) (result $s)))))
      (alias export $host "websocket-open-internal" (func $open))
      (core module $data
        (memory (export "memory") 1)
        (data (i32.const 64) "{peer}")
        (data (i32.const 128) "{{\\22accept\\22:true}}")
        (global $heap (mut i32) (i32.const 512))
        (func (export "alloc") (param i32 i32 i32 i32) (result i32)
          global.get $heap global.get $heap local.get 3 i32.add
          i32.const 7 i32.add i32.const -8 i32.and global.set $heap))
      (core instance $d (instantiate $data))
      (alias core export $d "memory" (core memory $mem))
      (alias core export $d "alloc" (core func $alloc))
      (core func $open (canon lower (func $open) (memory $mem) (realloc $alloc)))
      (core module $guest
        (import "h" "memory" (memory 1))
        (import "h" "open" (func $open (param i32 i32 i32 i32 i32 i32)))
        (func (export "open") (param i32 i32) (result i32)
          i32.const 64 i32.const {len(peer)} i32.const 0 i32.const 0
          i32.const 0 i32.const 0 call $open
          i32.const 0 i32.load8_u i32.eqz if unreachable end
          i32.const 0 i32.const 0 call $handle)
        (func $handle (export "handle") (param i32 i32) (result i32)
          i32.const 32 i32.const 128 i32.store
          i32.const 36 i32.const 15 i32.store i32.const 32))
      (core instance $g (instantiate $guest (with "h" (instance
        (export "memory" (memory $mem)) (export "open" (func $open))))))
      (func (export "handle") (param "input" string) (result string)
        (canon lift (core func $g "handle") (memory $mem) (realloc $alloc)))
      (func (export "open") (param "input" string) (result string)
        (canon lift (core func $g "open") (memory $mem) (realloc $alloc)))
    )""")
