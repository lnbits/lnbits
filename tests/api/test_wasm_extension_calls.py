import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from wasmtime import wat2wasm

from lnbits.core.crud.extensions import (
    create_installed_extension,
    create_user_extension,
    delete_installed_extension,
    update_installed_extension,
    update_user_extension,
)
from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import ExtensionPermission, UserExtension
from lnbits.core.wasm_ext.api.models import ExtensionApiRequest
from lnbits.core.wasm_ext.client.extensions import send_extension_api_request
from lnbits.core.wasm_ext.routes.api import register_wasm_extension_api_routes
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.loader import load_wasm_extension
from lnbits.helpers import sha256s
from tests.helpers import make_installable_extension

pytestmark = pytest.mark.usefixtures("app")


@pytest.fixture
async def peers(tmp_path, settings, user_headers_from, from_user):
    settings.lnbits_wasm_extensions_path = str(tmp_path)
    settings.lnbits_extensions_deactivate_all = False
    app = FastAPI()
    caller, target = [
        make_installable_extension("peer" + uuid4().hex[:8]) for _ in range(2)
    ]
    registry = core_app_extra.wasm_extension_registry
    try:
        for ext, peer in [(caller, target), (target, caller)]:
            ext.permissions = [
                ExtensionPermission(
                    id="extension.api.request",
                    policies=[{"id": peer.id, "access": ["read", "write"]}],
                )
            ]
            directory = tmp_path / ext.id
            directory.mkdir()
            routes = [
                ("GET", "/read", "read", "user"),
                ("POST", "/write", "write", "user"),
                ("GET", "/items/{item_id}", "echo", "user"),
                ("POST", "/items/{item_id}", "echo", "user"),
                ("GET", "/admin", "echo", "admin"),
                ("GET", "/cycle", "read", "user"),
            ]
            config = {
                "id": ext.id,
                "name": ext.name,
                "version": ext.version,
                "short_description": "Peer API test",
                "extension_type": "wasm",
                "permissions": [p.model_dump() for p in ext.permissions],
                "wasm": {
                    "module": "peer.wasm",
                    "exports": [
                        {"name": name, "visibility": "authenticated", "sync": True}
                        for name in ("read", "write", "echo")
                    ],
                },
                "api_routes": [
                    {"method": m, "path": p, "export": e, "auth": a}
                    for m, p, e, a in routes
                ],
            }
            (directory / "config.json").write_text(json.dumps(config))
            (directory / "peer.wasm").write_bytes(_component(peer.id))
            extension = load_wasm_extension(ext.id)
            registry.register(extension)
            register_wasm_extension_api_routes(app, extension)
            await create_installed_extension(ext)
            settings.lnbits_installed_extensions_ids.add(ext.id)
            await create_user_extension(
                UserExtension(user=from_user.id, extension=ext.id, active=True)
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=f"http://test/api/v1/ext/{caller.id}/",
            headers=user_headers_from,
        ) as client:
            yield client, caller, target
    finally:
        for ext in (caller, target):
            registry.unregister(ext.id)
            await delete_installed_extension(ext_id=ext.id)


@pytest.mark.anyio
async def test_real_wasm_calls(peers, from_user, mocker):
    client, caller, target = peers
    run = mocker.spy(invoke, "_invoke_wasm_extension_export_sync")
    response = await client.get("read")
    assert response.json() == {"itemId": "42", "q": "ok"}, response.text
    assert (await client.post("write")).json() == {
        "itemId": "42",
        "q": "ok",
        "count": 3,
    }
    assert [c.args[0].id for c in run.call_args_list] == [caller.id, target.id] * 2
    for call in run.call_args_list[1::2]:
        api = call.args[3]
        assert api.owner_id == sha256s(from_user.id)
        assert api.access_token is None


@pytest.mark.anyio
async def test_peer_access(peers, from_user, to_user, settings, mocker):
    client, caller, target = peers
    token = client.headers["authorization"].split()[1]
    policies = caller.permissions[0].policies

    async def send(path="/items/1", user=from_user.id, body=None, **kwargs):
        return await send_extension_api_request(
            caller.id,
            policies,
            user,
            token,
            ExtensionApiRequest(
                extension_id=target.id,
                path=path,
                body=body,
                method="GET" if body is None else "POST",
            ),
            **kwargs,
        )

    with pytest.raises(PermissionError, match="Undeclared"):
        await send("/api/v1/wallet")
    assert (await send(body="[]")).status_code == 400
    assert (await send("/admin")).status_code == 403
    assert (await send("/cycle")).status_code == 403
    async with invoke.owner_lock(target.id, sha256s(from_user.id), sync_export=True):
        async with asyncio.timeout(2):
            assert (await send()).status_code == 403
    with pytest.raises(ValueError, match="response is too large"):
        await send(max_response_bytes=1)
    busy = mocker.patch.object(invoke._peer_slots, "acquire", return_value=False)
    assert (await send()).status_code == 403
    busy.assert_called_once_with(blocking=False)
    mocker.stop(busy)
    assert (await send()).status_code == 200
    for ext in (caller, target):
        await create_user_extension(
            UserExtension(user=to_user.id, extension=ext.id, active=True)
        )
    with pytest.raises(PermissionError, match="mismatch"):
        await send(user=to_user.id)
    settings.lnbits_admin_only_extensions.add(target.id)
    with pytest.raises(PermissionError, match="not active"):
        await send()
    settings.lnbits_admin_only_extensions.discard(target.id)
    caller.permissions = [
        ExtensionPermission(
            id="extension.api.request",
            policies=[{"id": target.id, "access": ["write"]}],
        )
    ]
    await update_installed_extension(caller)
    with pytest.raises(PermissionError, match="cannot read"):
        await send()
    caller.permissions = [
        ExtensionPermission(id="extension.api.request", policies=policies)
    ]
    await update_installed_extension(caller)
    target.wasm_runtime_limits = {"wasm_runtime_max_request_bytes": 1}
    await update_installed_extension(target)
    assert (await send()).status_code == 400
    target.wasm_runtime_limits = {}
    target.active = False
    await update_installed_extension(target)
    with pytest.raises(PermissionError, match="not installed"):
        await send()
    target.active = True
    await update_installed_extension(target)
    await update_user_extension(
        UserExtension(user=from_user.id, extension=target.id, active=False)
    )
    with pytest.raises(PermissionError, match="not active"):
        await send()
    caller.permissions = []
    await update_installed_extension(caller)
    with pytest.raises(PermissionError, match="policy"):
        await send()


def _component(peer):
    # The caller returns the body string from the canonical HTTP response record
    # (offset 12). The target echoes its merged route payload.
    exports = "".join(
        f"""(func (export "{name}") (param "input" string) (result string)
            (canon lift (core func $g "{name}") (memory $mem) (realloc $alloc)))"""
        for name in ("read", "write", "echo")
    )
    return wat2wasm(f"""(component
      (import "lnbits:extension/host" (instance $host
        (type $req (record (field "extension-id" string) (field "method" string)
          (field "path" string) (field "body" (option string))))
        (export "request" (type $r (eq $req)))
        (type $res (record (field "status-code" u16)
          (field "headers" (list (tuple string string))) (field "body" string)))
        (export "response" (type $s (eq $res)))
        (export "extension-api-request" (func (param "request" $r) (result $s)))))
      (alias export $host "extension-api-request" (func $call))
      (core module $data
        (memory (export "memory") 1)
        (data (i32.const 64) "{peer}")
        (data (i32.const 128) "GETPOST")
        (data (i32.const 160) "/items/42?q=ok")
        (data (i32.const 192) "{{\\22count\\22:3}}")
        (global $heap (mut i32) (i32.const 512))
        (func (export "alloc") (param i32 i32 i32 i32) (result i32)
          global.get $heap global.get $heap local.get 3 i32.add
          i32.const 7 i32.add i32.const -8 i32.and global.set $heap))
      (core instance $d (instantiate $data))
      (alias core export $d "memory" (core memory $mem))
      (alias core export $d "alloc" (core func $alloc))
      (core func $call (canon lower (func $call) (memory $mem) (realloc $alloc)))
      (core module $guest
        (import "h" "memory" (memory 1))
        (import "h" "call" (func $call (param i32 i32 i32 i32 i32 i32 i32 i32 i32 i32)))
        (func (export "read") (param i32 i32) (result i32)
          i32.const 64 i32.const {len(peer)} i32.const 128 i32.const 3
          i32.const 160 i32.const 14 i32.const 0 i32.const 0 i32.const 0
          i32.const 0 call $call i32.const 12)
        (func (export "write") (param i32 i32) (result i32)
          i32.const 64 i32.const {len(peer)} i32.const 131 i32.const 4
          i32.const 160 i32.const 14 i32.const 1 i32.const 192 i32.const 11
          i32.const 0 call $call i32.const 12)
        (func (export "echo") (param i32 i32) (result i32)
          i32.const 0 local.get 0 i32.store
          i32.const 4 local.get 1 i32.store i32.const 0))
      (core instance $g (instantiate $guest (with "h" (instance
        (export "memory" (memory $mem)) (export "call" (func $call))))))
      {exports}
    )""")
