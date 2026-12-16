import json
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from bolt11 import decode
from fastapi import FastAPI, HTTPException
from lnurl import LnurlResponseException
from wasmtime import wat2wasm

from lnbits.app import register_new_wasm_ext_routes, unregister_wasm_ext_routes
from lnbits.core.crud.extensions import (
    create_installed_extension,
    delete_installed_extension,
    get_installed_extension,
    update_installed_extension,
)
from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import Extension, ExtensionPermissionsUpdate
from lnbits.core.services import lnurl
from lnbits.core.services.extensions import (
    activate_extension,
    deactivate_extension,
    uninstall_extension,
)
from lnbits.core.views.extension_api import api_update_extension_permissions
from lnbits.core.views.lnurl_api import lnurl_router
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.routes import (
    register_wasm_extension,
    unregister_wasm_extension,
)
from lnbits.core.wasm_ext.storage.crud import OWNER_ID_FIELD
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.loader import load_wasm_extension
from lnbits.helpers import sha256s
from lnbits.middleware import ExtensionsRedirectMiddleware
from tests.helpers import make_installable_extension, make_lnurl_pay_response

pytestmark = pytest.mark.anyio
ORIGIN = "https://instance.example"
LOOKUP = "/.well-known/lnurlp/alice"
PYTHON = [{"from_path": "/.well-known/lnurlp", "redirect_to_path": "/pay"}]


@pytest.fixture
async def handler(tmp_path, app, settings, monkeypatch, mocker):
    settings.lnbits_wasm_extensions_path = str(tmp_path / "extensions")
    settings.lnbits_data_folder = str(tmp_path)
    settings.lnbits_baseurl = ORIGIN
    settings.lnbits_extensions_deactivate_all = False
    settings.lnbits_ln_address_mode = "extension_only"
    router = FastAPI()
    router.add_middleware(ExtensionsRedirectMiddleware)
    router.include_router(lnurl_router)
    monkeypatch.setattr(core_app_extra, "local_lnurl_app", router)
    monkeypatch.setattr(
        core_app_extra,
        "register_new_wasm_ext_routes",
        register_new_wasm_ext_routes(router),
    )
    monkeypatch.setattr(
        core_app_extra, "unregister_wasm_ext_routes", unregister_wasm_ext_routes(router)
    )
    ext = make_installable_extension(f"addr_{uuid4().hex[:8]}")
    pay = make_lnurl_pay_response(callback=f"{ORIGIN}/api/v1/ext/{ext.id}/cb/shop")
    _write_extension(ext, pay.model_dump(mode="json"))
    loaded = load_wasm_extension(ext.id)
    ext.permissions = validate_wasm_extension_permissions(
        ext, loaded.config.permissions, loaded.config
    )
    outbound = mocker.patch.object(
        lnurl, "_send_lnurl_request", side_effect=AssertionError
    )
    await create_installed_extension(ext)
    try:
        await activate_extension(Extension.from_installable_ext(ext))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=router), base_url=ORIGIN
        ) as client:
            yield router, client, ext, pay
        outbound.assert_not_awaited()
    finally:
        unregister_wasm_extension(router, ext.id)
        await delete_installed_extension(ext_id=ext.id)


async def test_external_and_local_wasm_lnurl_payment(handler, mocker, to_wallet):
    router, client, ext, pay = handler
    forwarded = []

    @router.middleware("http")
    async def record_headers(request, call_next):
        if request.url.path.startswith(f"/api/v1/ext/{ext.id}/"):
            forwarded.append(request.headers)
        return await call_next(request)

    owner = sha256s(to_wallet.user)
    mocker.patch(
        "lnbits.core.wasm_ext.api.host.storage_get_public_row",
        return_value={"wallet_id": to_wallet.id, OWNER_ID_FIELD: owner},
    )
    run = mocker.spy(invoke, "_invoke_wasm_extension_export_sync")
    response = await client.get(
        LOOKUP.replace("alice", "Alice+Market") + "?username=other&usr=secret",
        headers={
            "Authorization": "Bearer secret",
            "Cookie": "a=b",
            "X-Api-Key": "secret",
        },
    )
    assert response.json()["callback"] == str(pay.callback)
    assert len(forwarded) == 1
    assert not {"authorization", "cookie", "x-api-key"}.intersection(forwarded[0])
    assert run.call_args.args[2] == {"name": "alice+market"}
    api = run.call_args.args[3]
    assert api.user_id is None and api.access_token is None
    external = await client.get(str(pay.callback), params={"amount": 3000})
    assert external.status_code == 200
    assert decode(external.json()["pr"]).amount_msat == 3000
    invoice = await lnurl.get_pr_from_lnurl("alice@instance.example", 3000)
    assert run.call_args.args[2] == {"id": "shop", "amount": "3000"}
    assert decode(invoice).description_hash == sha256(pay.metadata.encode()).hexdigest()
    assert invoice != external.json()["pr"]
    assert run.call_count == 4


async def test_second_wasm_handler_cannot_replace_the_first(handler):
    router, client, first, pay = handler
    second = make_installable_extension(f"addr_{uuid4().hex[:8]}")
    _write_extension(second, pay.model_dump(mode="json"))
    second.permissions = first.permissions
    await create_installed_extension(second)
    try:
        with pytest.raises(ValueError, match="Already mapped"):
            await register_wasm_extension(router, second.id)
        assert not core_app_extra.wasm_extension_registry.get(second.id)
        assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)
    finally:
        await delete_installed_extension(ext_id=second.id)


@pytest.mark.parametrize("mode", ["core_first", "extension_first", "extension_only"])
async def test_wasm_lightning_address_precedence(handler, settings, mocker, mode):
    _, client, ext, pay = handler
    settings.lnbits_ln_address_mode = mode
    mocker.patch(
        "lnbits.core.services.lightning_address.get_wallet_id_by_ln_address",
        side_effect={"shared": "wallet", "fallback": "wallet"}.get,
    )

    async def lookup(ext_id, export, payload, **kwargs):
        assert ext_id == ext.id and export == "address"
        if payload["name"] in {"shared", "alice"}:
            return pay.model_dump(mode="json")
        return {"status": "ERROR", "reason": "Unknown username"}

    guest = mocker.patch(
        "lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export",
        side_effect=lookup,
    )
    shared = await client.get("/.well-known/lnurlp/shared")
    if mode == "core_first":
        guest.assert_not_awaited()
        assert shared.json()["callback"].endswith("/wallet/shared/cb")
    else:
        assert shared.json()["callback"] == str(pay.callback)
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)
    fallback = await client.get("/.well-known/lnurlp/fallback")
    if mode == "extension_only":
        assert fallback.json()["status"] == "ERROR"
    else:
        assert fallback.json()["callback"].endswith("/wallet/fallback/cb")
    assert (await client.get("/.well-known/lnurlp/unknown")).json()["status"] == "ERROR"


async def test_wasm_address_dispatch_is_scoped(handler, mocker, settings):
    _, client, ext, pay = handler
    guest = mocker.patch("lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export")
    for value in ["a%3Fb", "a%252Fb", "%2E%2E", "alice%23b", "a" * 211]:
        assert (await client.get(f"/.well-known/lnurlp/{value}")).json()[
            "status"
        ] == "ERROR"
    for origin in [
        "https://other.example",
        "http://instance.example",
        ORIGIN + ":8443",
    ]:
        assert (await client.get(origin + LOOKUP)).json()["status"] == "ERROR"
    guest.assert_not_awaited()
    for data in [
        {},
        {"tag": "payRequest", "metadata": "[]"},
        {"tag": "withdrawRequest"},
        {"status": "ERROR"},
        {"callback": "https://other.example/cb"},
        {"callback": f"https://secret@instance.example/api/v1/ext/{ext.id}/cb/shop"},
        {"callback": ORIGIN + "/api/v1/lnurl/wallet/alice/cb"},
        {"callback": ORIGIN + "/api/v1/ext/other/cb/shop"},
        {"callback": f"{ORIGIN}/api/v1/ext/{ext.id}/unrelated"},
    ]:
        guest.return_value = pay.model_dump(mode="json") | data if data else {}
        assert (await client.get(LOOKUP)).json()["status"] == "ERROR"
    with pytest.raises(LnurlResponseException):
        await lnurl.request_lnurl_json(f"{ORIGIN}/api/v1/ext/{ext.id}/unrelated")
    settings.lnbits_baseurl = "https://localhost"
    guest.reset_mock()
    await client.get("https://localhost" + LOOKUP)
    guest.assert_not_awaited()


async def test_wasm_address_does_not_dispatch_shadowed_route(handler, mocker, settings):
    router, client, ext, _ = handler
    guest = mocker.patch("lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export")
    settings.activate_extension_paths(
        "other",
        [
            {
                "from_path": f"/api/v1/ext/{ext.id}/well-known",
                "redirect_to_path": "/other",
                "header_filters": {"accept": "application/json"},
            }
        ],
    )
    assert (await client.get(LOOKUP)).json()["status"] == "ERROR"
    settings.deactivate_extension_paths("other")
    path = ext.wasm_ext_dir / "config.json"
    config = json.loads(path.read_text())
    config["api_routes"].insert(
        0,
        {
            "method": "GET",
            "path": "/well-known/alice",
            "auth": "public",
            "export": "invoice",
        },
    )
    path.write_text(json.dumps(config))
    await register_wasm_extension(router, ext.id)
    assert (await client.get(LOOKUP)).json()["status"] == "ERROR"
    guest.assert_not_awaited()


async def test_wasm_handler_lifecycle_and_conflicts(handler, settings):
    router, client, ext, pay = handler
    grant = ExtensionPermissionsUpdate(permissions=ext.permissions)
    with pytest.raises(ValueError, match="Already mapped"):
        settings.activate_extension_paths("python", PYTHON)
    await api_update_extension_permissions(ext.id, ExtensionPermissionsUpdate())
    assert not settings.find_extension_redirect(LOOKUP, [])
    assert (await client.get(LOOKUP)).json()["status"] == "ERROR"
    assert (await client.get(str(pay.callback))).status_code == 403
    with pytest.raises(LnurlResponseException):
        await lnurl.request_lnurl_json(str(pay.callback))

    settings.activate_extension_paths("python", PYTHON)
    with pytest.raises(HTTPException, match="Already mapped"):
        await api_update_extension_permissions(ext.id, grant)
    stored = await get_installed_extension(ext.id)
    assert stored and not stored.permissions
    settings.deactivate_extension_paths("python")
    await api_update_extension_permissions(ext.id, grant)
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)
    await deactivate_extension(ext.id)
    assert not settings.find_extension_redirect(LOOKUP, [])
    assert (await client.get(LOOKUP)).json()["status"] == "ERROR"
    await activate_extension(Extension.from_installable_ext(ext))
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)

    unregister_wasm_extension(router, ext.id)
    assert not settings.find_extension_redirect(LOOKUP, [])
    await register_wasm_extension(router, ext.id)
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)
    config_path = ext.wasm_ext_dir / "config.json"
    config = json.loads(config_path.read_text())
    config["api_routes"][0]["path"] = "/new/{username}"
    config_path.write_text(json.dumps(config))
    await register_wasm_extension(router, ext.id)
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)
    assert (
        await client.get(f"/api/v1/ext/{ext.id}/well-known/alice")
    ).status_code == 404
    await uninstall_extension(ext.id)
    assert not settings.find_extension_redirect(LOOKUP, [])
    assert (await client.get(str(pay.callback))).status_code == 404


async def test_upgrade_drops_handler_and_missing_grant_never_registers(
    handler, settings
):
    router, client, ext, _ = handler
    ext.permissions = []
    await update_installed_extension(ext)
    assert (await client.get(LOOKUP)).json()["status"] == "ERROR"
    await register_wasm_extension(router, ext.id)
    assert not settings.find_extension_redirect(LOOKUP, [])
    path = ext.wasm_ext_dir / "config.json"
    config = json.loads(path.read_text())
    await api_update_extension_permissions(
        ext.id,
        ExtensionPermissionsUpdate(
            permissions=load_wasm_extension(ext.id).config.permissions
        ),
    )
    assert settings.find_extension_redirect(LOOKUP, [])
    config.update(api_routes=[], permissions=[])
    path.write_text(json.dumps(config))
    await register_wasm_extension(router, ext.id)
    assert not settings.find_extension_redirect(LOOKUP, [])


def _write_extension(ext, response):
    ext.wasm_ext_dir.mkdir(parents=True)
    public = {"method": "GET", "auth": "public"}
    config = {
        "id": ext.id,
        "name": ext.name,
        "version": ext.version,
        "short_description": "Address test",
        "extension_type": "wasm",
        "wasm": {
            "module": "guest.wasm",
            "exports": [
                {"name": name, "visibility": "public"}
                for name in ("address", "invoice")
            ],
        },
        "permissions": [
            {"id": "lnurl.address_handler"},
            {
                "id": "wallet.create_invoice_public",
                "policies": [{"table": "shops", "wallet_field": "wallet_id"}],
            },
        ],
        "api_routes": [
            {
                **public,
                "path": "/well-known/{username}",
                "export": "address",
                "path_params": {"username": "name"},
                "lightning_address_handler": True,
            },
            {
                **public,
                "path": "/cb/{id}",
                "export": "invoice",
                "lightning_address_callback": True,
            },
            {
                **public,
                "path": "/unrelated",
                "export": "address",
                "openapi": "operation.json#/op",
            },
        ],
    }
    (ext.wasm_ext_dir / "config.json").write_text(json.dumps(config))
    (ext.wasm_ext_dir / "operation.json").write_text(
        '{"op":{"x-lnbits-local-lnurl":true}}'
    )
    (ext.wasm_ext_dir / "guest.wasm").write_bytes(_component(response))


def _component(response):
    # A real component returns metadata and requests a fixed 3 sat invoice from
    # the public host API. The callback wraps the returned BOLT11 in {"pr":"…"}.
    data = json.dumps(response)
    metadata = response["metadata"].encode().hex()
    return wat2wasm(
        f"""(component
        (import "lnbits:extension/host" (instance $host
            (type $req (record (field "source-id" string) (field "amount" f64)
                (field "currency" string) (field "unhashed-description" string)))
            (export "request" (type $request (eq $req)))
            (type $res (record (field "payment-request" string)))
            (export "response" (type $response (eq $res)))
            (export "create-invoice-public"
                (func (param "request" $request) (result $response)))))
        (core module $mem
            (memory (export "memory") 1)
            (data (i32.const 16) "shopsat")
            (data (i32.const 32) "{metadata}")
            (data (i32.const 512) {json.dumps(data)})
            (data (i32.const 2048) "{{\\22pr\\22:\\22")
            (global $heap (mut i32) (i32.const 4096))
            (func (export "alloc") (param i32 i32 i32 i32) (result i32)
                global.get $heap global.get $heap local.get 3 i32.add global.set $heap))
        (core instance $m (instantiate $mem))
        (alias core export $m "memory" (core memory $memory))
        (alias core export $m "alloc" (core func $alloc))
        (alias export $host "create-invoice-public" (func $create))
        (core func $invoice
            (canon lower (func $create) (memory $memory) (realloc $alloc)))
        (core module $guest
            (import "host" "memory" (memory 1))
            (import "host" "invoice"
                (func $create (param i32 i32 f64 i32 i32 i32 i32 i32)))
            (func (export "address") (param i32 i32) (result i32)
                i32.const 0 i32.const 512 i32.store
                i32.const 4 i32.const {len(data)} i32.store i32.const 0)
            (func (export "invoice") (param i32 i32) (result i32) (local $n i32)
                i32.const 16 i32.const 4 f64.const 3 i32.const 20 i32.const 3
                i32.const 32 i32.const {len(metadata)} i32.const 0 call $create
                i32.const 4 i32.load local.set $n
                i32.const 2055 i32.const 0 i32.load local.get $n memory.copy
                i32.const 2055 local.get $n i32.add i32.const 0x7d22 i32.store16
                i32.const 0 i32.const 2048 i32.store
                i32.const 4 local.get $n i32.const 9 i32.add i32.store i32.const 0))
        (core instance $i (instantiate $guest (with "host" (instance
            (export "memory" (memory $memory)) (export "invoice" (func $invoice))))))
        (func (export "address") (param "input" string) (result string)
            (canon lift (core func $i "address") (memory $memory) (realloc $alloc)))
        (func (export "invoice") (param "input" string) (result string)
            (canon lift (core func $i "invoice") (memory $memory) (realloc $alloc))))"""
    )
