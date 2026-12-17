import asyncio
import json
import zipfile
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from bolt11 import decode
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse
from lnurl import LnurlResponseException
from wasmtime import wat2wasm

from lnbits.app import (
    register_new_ratelimiter,
    register_new_wasm_ext_routes,
    unregister_wasm_ext_routes,
)
from lnbits.core.crud import get_db_version
from lnbits.core.crud.extensions import (
    create_installed_extension,
    delete_installed_extension,
    get_installed_extension,
    update_installed_extension,
)
from lnbits.core.crud.payments import get_wallet_payment
from lnbits.core.crud.wallets import create_wallet
from lnbits.core.db import core_app_extra
from lnbits.core.helpers import load_disabled_extension_list
from lnbits.core.models.extensions import (
    CreateExtension,
    Extension,
    ExtensionPermissionsUpdate,
    InstallableExtension,
)
from lnbits.core.services import extensions, lnurl
from lnbits.core.services.extensions import (
    activate_extension,
    auto_update_extensions,
    deactivate_extension,
    uninstall_extension,
)
from lnbits.core.views import extension_api
from lnbits.core.views.extension_api import (
    api_install_extension,
    api_update_extension_permissions,
)
from lnbits.core.views.lnurl_api import lnurl_router
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.routes import (
    register_wasm_extension,
    unregister_wasm_extension,
)
from lnbits.core.wasm_ext.storage.crud import (
    migrate_wasm_extension_database,
    storage_set_row,
)
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.component import WasmCompilationError
from lnbits.core.wasm_ext.wasm.loader import load_wasm_extension
from lnbits.helpers import sha256s
from lnbits.middleware import ExtensionsRedirectMiddleware, add_ratelimit_middleware
from tests.helpers import (
    make_extension_release,
    make_installable_extension,
    make_lnurl_pay_response,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("app")]
ORIGIN = "https://instance.example"
LOOKUP = "/.well-known/lnurlp/alice"
PYTHON = [{"from_path": "/.well-known/lnurlp", "redirect_to_path": "/pay"}]


@pytest.fixture
async def handler(tmp_path, settings, monkeypatch, mocker):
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


async def test_external_and_local_wasm_lnurl_payment(
    handler, mocker, to_wallet, from_user, settings
):
    router, client, ext, pay = handler
    forwarded = []

    @router.middleware("http")
    async def record_headers(request, call_next):
        if request.url.path.startswith(f"/api/v1/ext/{ext.id}/"):
            forwarded.append(request.headers)
        return await call_next(request)

    settings.lnbits_ln_address_mode = "extension_first"
    core = await create_wallet(user_id=from_user.id, wallet_name="Core")
    assert core.lightning_address and core.id != to_wallet.id
    await migrate_wasm_extension_database(ext)
    await storage_set_row(
        ext.id,
        "shops",
        {"id": "shop", "wallet_id": to_wallet.id},
        sha256s(to_wallet.user),
    )
    run = mocker.spy(invoke, "_invoke_wasm_extension_export_sync")
    response = await client.get(
        LOOKUP.replace("alice", core.lightning_address.upper() + "+Market")
        + "?username=other&usr=secret",
        headers={
            "Authorization": "Bearer secret",
            "Cookie": "a=b",
            "X-Api-Key": "secret",
        },
    )
    assert response.json()["callback"] == str(pay.callback)
    assert len(forwarded) == 1
    assert not {"authorization", "cookie", "x-api-key"}.intersection(forwarded[0])
    assert run.call_args.args[2] == {"name": core.lightning_address + "+market"}
    api = run.call_args.args[3]
    assert api.user_id is None and api.access_token is None
    external = await client.get(str(pay.callback), params={"amount": 3000})
    assert external.status_code == 200
    assert decode(external.json()["pr"]).amount_msat == 3000
    payment_hash = decode(external.json()["pr"]).payment_hash
    assert await get_wallet_payment(to_wallet.id, payment_hash)
    assert not await get_wallet_payment(core.id, payment_hash)
    invoice = await lnurl.get_pr_from_lnurl(
        f"{core.lightning_address}@instance.example", 3000
    )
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
        return {
            "status": "ERROR",
            "code": "ADDRESS_NOT_FOUND",
            "reason": "Unknown username",
        }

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


async def test_extension_first_only_falls_back_on_explicit_miss(
    handler, settings, from_user
):
    router, client, ext, pay = handler
    settings.lnbits_ln_address_mode = "extension_first"
    wallet = await create_wallet(user_id=from_user.id, wallet_name="Shared")
    name = wallet.lightning_address
    assert name
    path = f"/.well-known/lnurlp/{name}"
    missing = {"status": "ERROR", "code": "ADDRESS_NOT_FOUND", "reason": "Unknown"}

    @router.middleware("http")
    async def handler_response(request, call_next):
        if request.url.path.startswith(f"/api/v1/ext/{ext.id}/"):
            if isinstance(reply, Exception):
                raise reply
            return reply
        return await call_next(request)

    for reply in [
        Response(status_code=429),
        Response(status_code=500),
        JSONResponse(missing, status_code=404),
        TimeoutError(),
        RuntimeError("handler failed"),
        Response("invalid JSON"),
        JSONResponse({"status": "ERROR", "reason": "Unknown username"}),
        JSONResponse({"status": "ERROR", "code": "ADDRESS_NOT_FOUND"}),
        JSONResponse(missing | {"reason": " "}),
        JSONResponse(missing | {"code": "UNAVAILABLE"}),
        JSONResponse(missing | {"callback": str(pay.callback)}),
        JSONResponse({"tag": "payRequest"}),
        JSONResponse(
            pay.model_dump(mode="json") | {"callback": "https://other.example/cb"}
        ),
    ]:
        result = (await client.get(path)).json()
        assert result.get("status") == "ERROR" and "callback" not in result, reply
    reply = JSONResponse(missing)
    assert (await client.get(path)).json()["callback"].endswith(f"/wallet/{name}/cb")
    settings.deactivate_extension_paths(ext.id)
    assert (await client.get(path)).json()["callback"].endswith(f"/wallet/{name}/cb")
    settings.activate_extension_paths("python", PYTHON)
    assert (await client.get(path)).json()["callback"].endswith(f"/wallet/{name}/cb")


async def test_external_client_limits_are_independent(handler, settings, monkeypatch):
    router, _, ext, pay = handler
    settings.lnbits_rate_limit_no = 1
    settings.lnbits_rate_limit_unit = "minute"
    monkeypatch.setattr(
        core_app_extra, "register_new_ratelimiter", register_new_ratelimiter(router)
    )
    add_ratelimit_middleware(router)
    seen = []

    @router.middleware("http")
    async def record_client(request, call_next):
        if request.url.path.startswith(f"/api/v1/ext/{ext.id}/"):
            assert "x-forwarded-for" not in request.headers
            seen.append(request.client)
        return await call_next(request)

    clients = [("192.0.2.1", 1234), ("192.0.2.2", 5678)]
    for peer in clients:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=router, client=peer), base_url=ORIGIN
        ) as client:
            response = await client.get(
                LOOKUP, headers={"X-Forwarded-For": "192.0.2.3"}
            )
            assert response.json()["callback"] == str(pay.callback)
            assert (await client.get(LOOKUP)).status_code == 429
    assert seen == clients


async def test_lookup_without_a_client_fails_closed(handler, settings, from_user):
    router, client, _, _ = handler
    settings.lnbits_ln_address_mode = "extension_first"
    wallet = await create_wallet(user_id=from_user.id)

    @router.middleware("http")
    async def remove_client(request, call_next):
        request.scope["client"] = None
        return await call_next(request)

    result = await client.get(f"/.well-known/lnurlp/{wallet.lightning_address}")
    assert result.json()["status"] == "ERROR"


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


@pytest.mark.parametrize("owner", ["python", "wasm"])
async def test_conflicting_install_and_upgrade_preserve_state(
    handler, settings, mocker, owner
):
    router, client, current, pay = handler
    if owner == "python":
        await deactivate_extension(current.id)
        settings.activate_extension_paths("python", PYTHON)
    redirects = list(settings.lnbits_extensions_redirects)
    ext = make_installable_extension(f"other_{uuid4().hex[:8]}")
    request = _mock_release_download(mocker, current, ext.id)
    with pytest.raises(HTTPException, match="Already mapped") as exc:
        await api_install_extension(request)
    assert exc.value.status_code == 400
    assert not ext.wasm_ext_dir.exists() and not ext.zip_path.exists()
    assert await get_installed_extension(ext.id) is None
    assert await get_db_version(ext.id) is None

    # The same release can be installed without the address grant.
    request.permissions = []
    try:
        await api_install_extension(request)
        before = await get_installed_extension(ext.id)
        assert before and before.active and not before.permissions
        archive = ext.zip_path.read_bytes()
        config = (ext.wasm_ext_dir / "config.json").read_bytes()
        version = await get_db_version(ext.id)
        assert version and version.version == 2
        loaded = core_app_extra.wasm_extension_registry.get(ext.id)
        assert loaded
        request = _mock_release_download(mocker, current, ext.id, "3.0.0")
        with pytest.raises(HTTPException, match="Already mapped"):
            await api_install_extension(request)
        assert await get_installed_extension(ext.id) == before
        assert await get_db_version(ext.id) == version
        assert ext.zip_path.read_bytes() == archive
        assert (ext.wasm_ext_dir / "config.json").read_bytes() == config
        assert core_app_extra.wasm_extension_registry.get(ext.id) is loaded
        assert ext.id not in settings.lnbits_deactivated_extensions
        assert settings.lnbits_extensions_redirects == redirects
        if owner == "wasm":
            assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)
    finally:
        unregister_wasm_extension(router, ext.id)
        await delete_installed_extension(ext_id=ext.id)


async def test_invalid_upgrade_archive_preserves_current_handler(handler, mocker):
    _, client, ext, pay = handler
    with zipfile.ZipFile(ext.zip_path, "w") as archive:
        archive.write(ext.wasm_ext_dir / "config.json", f"{ext.id}/config.json")
    previous = ext.zip_path.read_bytes()
    request = _mock_release_download(mocker, ext, ext.id, archive_hash="0" * 64)
    with pytest.raises(HTTPException, match="hash") as exc:
        await api_install_extension(request)
    assert exc.value.status_code == 400
    assert ext.zip_path.read_bytes() == previous
    assert load_wasm_extension(ext.id).version == ext.version
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)


async def test_current_handler_can_upgrade(handler, settings, mocker):
    _, client, ext, pay = handler
    request = _mock_release_download(mocker, ext, ext.id)
    await api_install_extension(request)
    stored = await get_installed_extension(ext.id)
    assert stored and stored.active and stored.version == request.version
    redirect = settings.find_extension_redirect(LOOKUP, [])
    assert redirect and redirect.ext_id == ext.id
    assert redirect.redirect_to_path == "/v2/{username}"
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)


async def test_manual_upgrade_can_remove_address_grant(handler, settings, mocker):
    _, client, ext, pay = handler
    request = _mock_release_download(mocker, ext, ext.id)
    request.permissions = []
    await api_install_extension(request)
    stored = await get_installed_extension(ext.id)
    assert stored and stored.active and not stored.permissions
    assert stored.meta and not stored.meta.lightning_address_pending
    assert not settings.find_extension_redirect(LOOKUP, [])
    assert (await client.get(str(pay.callback))).status_code == 403


async def test_manual_upgrade_preflight_preserves_handler(handler, settings, mocker):
    _, client, ext, pay = handler
    before = await get_installed_extension(ext.id)
    ext.zip_path.write_bytes(b"previous archive")
    request = _mock_release_download(mocker, ext, ext.id)
    request.permissions = ext.permissions * 2
    with pytest.raises(HTTPException, match="duplicate"):
        await api_install_extension(request)
    assert await get_installed_extension(ext.id) == before
    assert ext.zip_path.read_bytes() == b"previous archive"
    assert load_wasm_extension(ext.id).version == ext.version
    assert not settings.address_handler_reserved(ext.id)
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)


@pytest.mark.parametrize("reload_active", [False, True])
async def test_automatic_update_checks_conflicts_before_deactivation(
    handler, settings, mocker, reload_active
):
    _, _, ext, _ = handler
    if reload_active:
        settings.lnbits_autoupdate_extensions_interval_hours = 1
        settings.set_extension_redirects(ext.id, [])
    else:
        await deactivate_extension(ext.id)
    settings.activate_extension_paths("python", PYTHON)
    ext.zip_path.write_bytes(b"previous archive")
    before = await get_installed_extension(ext.id)
    _mock_release_download(mocker, ext, ext.id)
    await auto_update_extensions(reload_active=reload_active)
    assert await get_installed_extension(ext.id) == before
    assert (ext.id in settings.lnbits_deactivated_extensions) == (not reload_active)
    assert await get_db_version(ext.id) is None
    assert ext.zip_path.read_bytes() == b"previous archive"
    assert load_wasm_extension(ext.id).version == ext.version
    redirect = settings.find_extension_redirect(LOOKUP, [])
    assert redirect and redirect.ext_id == "python"
    # The same automatic update proceeds once the conflicting slot is free.
    settings.deactivate_extension_paths("python")
    await auto_update_extensions(reload_active=reload_active)
    updated = await get_installed_extension(ext.id)
    assert updated and updated.version == "2.0.0" and updated.active == reload_active
    redirect = settings.find_extension_redirect(LOOKUP, [])
    if reload_active:
        assert redirect and redirect.ext_id == ext.id
    else:
        assert not redirect


@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
@pytest.mark.parametrize(
    ("outcome", "release"),
    [
        ("success", None),
        ("failure", "deactivate"),
        ("cancel", "revoke"),
        ("activation_failure", "uninstall"),
    ],
)
async def test_upgrade_keeps_address_reserved(
    handler, from_user, settings, mocker, monkeypatch, outcome, release, manual
):
    router, client, ext, pay = handler
    settings.lnbits_ln_address_mode = "extension_first"
    settings.lnbits_autoupdate_extensions_interval_hours = 1
    wallet = await create_wallet(user_id=from_user.id)
    assert wallet.lightning_address
    path = f"/.well-known/lnurlp/{wallet.lightning_address}"
    assert (await client.get(path)).json()["callback"] == str(pay.callback)
    request = _mock_release_download(mocker, ext, ext.id)
    entered, resume = asyncio.Event(), asyncio.Event()
    migrate = extensions.migrate_extension_database

    async def paused_migration(candidate, version):
        await migrate(candidate, version)
        entered.set()
        await resume.wait()
        if outcome == "failure":
            raise ValueError("migration failed")

    monkeypatch.setattr(extensions, "migrate_extension_database", paused_migration)
    if outcome == "activation_failure":
        mocker.patch.object(
            extensions, "ensure_wasm_extension_schedules", side_effect=ValueError
        )
    task = asyncio.create_task(
        api_install_extension(request)
        if manual
        else auto_update_extensions(reload_active=True)
    )
    try:
        await asyncio.wait_for(entered.wait(), 10)
        during = (await client.get(path)).json()
        callback_status = (await client.get(str(pay.callback))).status_code
        with pytest.raises(ValueError, match="Already mapped"):
            settings.activate_extension_paths("python", PYTHON)
    finally:
        if outcome == "cancel":
            task.cancel()
        resume.set()
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        elif manual and outcome != "success":
            with pytest.raises(HTTPException):
                await task
        else:
            await task

    assert during.get("status") == "ERROR" and "callback" not in during
    assert callback_status == 403
    assert ext.wasm_ext_dir.is_dir()
    stored = await get_installed_extension(ext.id)
    assert stored and stored.meta
    if outcome == "success":
        assert stored.active and not stored.meta.lightning_address_pending
        assert (await client.get(path)).json()["callback"] == str(pay.callback)
        redirect = settings.find_extension_redirect(path, [])
        assert redirect and redirect.redirect_to_path == "/v2/{username}"
        return

    assert not stored.active and stored.meta.lightning_address_pending
    assert (await client.get(path)).json()["status"] == "ERROR"
    # Rebuild the startup state from the real installed-extension record.
    unregister_wasm_extension(router, ext.id)
    settings.lnbits_address_handler_reservation = None
    settings.lnbits_deactivated_extensions.discard(ext.id)
    await load_disabled_extension_list()
    assert ext.id in settings.lnbits_deactivated_extensions
    assert (await client.get(path)).json()["status"] == "ERROR"
    with pytest.raises(ValueError, match="Already mapped"):
        settings.activate_extension_paths("python", PYTHON)
    if release == "deactivate":
        await deactivate_extension(ext.id)
    elif release == "revoke":
        await api_update_extension_permissions(ext.id, ExtensionPermissionsUpdate())
    else:
        await uninstall_extension(ext.id)
    await load_disabled_extension_list()
    assert not settings.find_extension_redirect(path, [])
    assert (
        (await client.get(path))
        .json()["callback"]
        .endswith(f"/wallet/{wallet.lightning_address}/cb")
    )


@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
async def test_cancel_after_reservation_release_commit(
    handler, settings, mocker, manual
):
    _, client, ext, pay = handler
    settings.lnbits_autoupdate_extensions_interval_hours = 1
    request = _mock_release_download(mocker, ext, ext.id)

    async def cancel_after_release(candidate):
        await update_installed_extension(candidate)
        if candidate.active and not candidate.meta.lightning_address_pending:
            raise asyncio.CancelledError

    save = mocker.patch.object(
        extensions, "update_installed_extension", side_effect=cancel_after_release
    )
    with pytest.raises(asyncio.CancelledError):
        if manual:
            await api_install_extension(request)
        else:
            await auto_update_extensions(reload_active=True)
    mocker.stop(save)
    stored = await get_installed_extension(ext.id)
    assert stored and stored.meta and stored.meta.lightning_address_pending
    assert not stored.active
    assert (await client.get(LOOKUP)).json()["status"] == "ERROR"
    await activate_extension(Extension.from_installable_ext(stored))
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)


@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
@pytest.mark.parametrize("failure", ["reserve", "compile"])
async def test_upgrade_failure_before_replacement_restores_handler(
    handler, settings, mocker, failure, manual
):
    _, client, ext, pay = handler
    settings.lnbits_autoupdate_extensions_interval_hours = 1
    ext.zip_path.write_bytes(b"previous archive")
    request = _mock_release_download(mocker, ext, ext.id)
    if failure == "reserve":
        failed = mocker.patch.object(
            extensions, "update_installed_extension", side_effect=RuntimeError
        )
    else:
        failed = mocker.patch.object(
            extensions,
            "warm_wasm_extension",
            side_effect=WasmCompilationError("invalid"),
        )
    if manual:
        with pytest.raises(HTTPException):
            await api_install_extension(request)
    else:
        await auto_update_extensions(reload_active=True)
    failed.assert_called_once()
    stored = await get_installed_extension(ext.id)
    assert stored and stored.active and stored.version == ext.version
    assert ext.zip_path.read_bytes() == b"previous archive"
    assert load_wasm_extension(ext.id).version == ext.version
    assert (await client.get(LOOKUP)).json()["callback"] == str(pay.callback)


@pytest.mark.parametrize("grant_first", [False, True])
async def test_permission_writes_serialize_before_reading(
    handler, mocker, monkeypatch, settings, grant_first
):
    _, _, ext, _ = handler
    grant = ExtensionPermissionsUpdate(permissions=ext.permissions)
    revoke = ExtensionPermissionsUpdate()
    if grant_first:
        await api_update_extension_permissions(ext.id, revoke)
    first, second = (grant, revoke) if grant_first else (revoke, grant)
    committed, resume, started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reads = mocker.spy(extension_api, "get_installed_extension")

    async def save(candidate):
        await update_installed_extension(candidate)
        if not committed.is_set():
            committed.set()
            await resume.wait()

    async def second_request():
        started.set()
        await api_update_extension_permissions(ext.id, second)

    monkeypatch.setattr(extension_api, "update_installed_extension", save)
    async with asyncio.TaskGroup() as group:
        group.create_task(api_update_extension_permissions(ext.id, first))
        await asyncio.wait_for(committed.wait(), 10)
        group.create_task(second_request())
        await started.wait()
        assert reads.await_count == 1
        resume.set()
    stored = await get_installed_extension(ext.id)
    assert stored and stored.permissions == second.permissions
    assert bool(settings.find_extension_redirect(LOOKUP, [])) == bool(
        second.permissions
    )


@pytest.mark.parametrize("grant", [False, True])
@pytest.mark.parametrize("committed", [False, True])
async def test_permission_write_failure_reconciles_persisted_state(
    handler, monkeypatch, settings, grant, committed
):
    _, _, ext, _ = handler
    if grant:
        await api_update_extension_permissions(ext.id, ExtensionPermissionsUpdate())
    data = ExtensionPermissionsUpdate(permissions=ext.permissions if grant else [])

    async def interrupted(candidate):
        if committed:
            await update_installed_extension(candidate)
            raise asyncio.CancelledError
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(extension_api, "update_installed_extension", interrupted)
    with pytest.raises(asyncio.CancelledError if committed else RuntimeError):
        await api_update_extension_permissions(ext.id, data)
    stored = await get_installed_extension(ext.id)
    assert stored and bool(stored.permissions) == (grant if committed else not grant)
    assert bool(settings.find_extension_redirect(LOOKUP, [])) == bool(
        stored.permissions
    )


async def test_concurrent_grants_are_exclusive_across_extensions(
    handler, monkeypatch, settings
):
    router, _, first, pay = handler
    grant = ExtensionPermissionsUpdate(permissions=first.permissions)
    await api_update_extension_permissions(first.id, ExtensionPermissionsUpdate())
    other = make_installable_extension(f"other_{uuid4().hex[:8]}")
    _write_extension(other, pay.model_dump(mode="json"))
    await create_installed_extension(other)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause_first(candidate):
        if candidate.id == first.id:
            entered.set()
            await resume.wait()
        await update_installed_extension(candidate)

    monkeypatch.setattr(extension_api, "update_installed_extension", pause_first)
    try:
        await activate_extension(Extension.from_installable_ext(other))
        async with asyncio.TaskGroup() as group:
            group.create_task(api_update_extension_permissions(first.id, grant))
            await asyncio.wait_for(entered.wait(), 10)
            with pytest.raises(HTTPException, match="Already mapped"):
                await asyncio.wait_for(
                    api_update_extension_permissions(other.id, grant), 10
                )
            resume.set()
        current = settings.find_extension_redirect(LOOKUP, [])
        assert current and current.ext_id == first.id
        stored = await get_installed_extension(other.id)
        assert stored and not stored.permissions
    finally:
        unregister_wasm_extension(router, other.id)
        await delete_installed_extension(ext_id=other.id)


def _mock_release_download(mocker, source, ext_id, version="2.0.0", archive_hash=None):
    release = make_extension_release(ext_id, version)
    release.hash = archive_hash
    mocker.patch.object(
        InstallableExtension, "get_extension_release", return_value=release
    )

    async def latest(installed):
        return release if installed.id == ext_id else None

    mocker.patch.object(InstallableExtension, "find_latest_compatible_release", latest)

    async def download(_url, path):
        config = json.loads((source.wasm_ext_dir / "config.json").read_text())
        config.update(id=ext_id, version=version)
        config["api_routes"][0]["path"] = f"/v{version[0]}/{{username}}"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{ext_id}/config.json", json.dumps(config))
            for name in ("guest.wasm", "operation.json", "storage/schema.json"):
                archive.write(source.wasm_ext_dir / name, f"{ext_id}/{name}")
            archive.write(
                source.wasm_ext_dir / "storage/migrations/001_init.json",
                f"{ext_id}/storage/migrations/00{version[0]}_init.json",
            )

    mocker.patch(
        "lnbits.core.models.extensions.download_url_async", side_effect=download
    )
    return CreateExtension(
        ext_id=ext_id,
        version=version,
        archive=release.archive,
        source_repo=release.source_repo,
        permissions=source.permissions,
    )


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
    storage = ext.wasm_ext_dir / "storage"
    (storage / "migrations").mkdir(parents=True)
    fields = [{"name": key, "type": "string"} for key in ("id", "wallet_id")]
    (storage / "schema.json").write_text(
        json.dumps({"tables": {"shops": {"fields": fields}}})
    )
    operation = {"op": "create_table", "table": "shops", "fields": fields}
    (storage / "migrations/001_init.json").write_text(
        json.dumps({"operations": [operation]})
    )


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
