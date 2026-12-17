import asyncio
import base64
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image
from wasmtime import Config, Engine, Store, component, wat2wasm

from lnbits.core import migrations
from lnbits.core.crud.assets import get_user_asset, get_user_assets_count
from lnbits.core.crud.extensions import (
    create_installed_extension,
    delete_installed_extension,
    get_wasm_invocation,
    update_installed_extension,
)
from lnbits.core.db import core_app_extra, db
from lnbits.core.models.extensions import ExtensionPermission
from lnbits.core.services import assets
from lnbits.core.services import extensions as invocations
from lnbits.core.services.assets import create_user_asset
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.api.registry import extension_api_contract
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.host import add_extension_host_imports
from lnbits.db import DB_TYPE, SQLITE, Database
from tests.helpers import get_png_bytes, make_installable_extension, make_upload_file


@pytest.fixture
async def extensions(app, settings):
    settings.lnbits_extensions_deactivate_all = False
    registry = core_app_extra.wasm_extension_registry
    entries = []
    for _ in range(2):
        ext = make_installable_extension("images" + uuid4().hex[:8])
        ext.permissions = [ExtensionPermission(id="assets")]
        await create_installed_extension(ext)
        registry.register(ext)
        entries.append(ext)
    try:
        yield entries
    finally:
        for ext in entries:
            registry.unregister(ext.id)
            await delete_installed_extension(ext_id=ext.id)


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["fresh", "column", "index"])
async def test_existing_asset_migration(tmp_path, settings, stage):
    if DB_TYPE != SQLITE:
        pytest.skip("Temporary database is SQLite-only")
    settings.lnbits_data_folder = str(tmp_path)
    database = Database("asset_migration")
    data = get_png_bytes()
    thumbnail = base64.b64encode(data).decode()
    try:
        async with database.connect() as conn:
            await migrations.m037_create_assets_table(conn)
            await conn.execute(
                """INSERT INTO assets
                   (id, user_id, mime_type, name, size_bytes, thumbnail_base64, data)
                   VALUES ('legacy','alice','image/png','photo',:size,:thumb,:data)""",
                {"size": len(data), "thumb": thumbnail, "data": data},
            )
            if stage != "fresh":
                await conn.execute(
                    "ALTER TABLE assets ADD COLUMN ext_id TEXT DEFAULT NULL"
                )
                await conn.execute(
                    "UPDATE assets SET ext_id = 'gallery', is_public = true"
                )
            if stage == "index":
                await conn.execute(
                    "CREATE INDEX idx_assets_user_ext ON assets (user_id, ext_id)"
                )
            await migrations.m060_add_asset_extension(conn)
            await migrations.m060_add_asset_extension(conn)
            columns = await conn.fetchall("PRAGMA index_info(idx_assets_user_ext)")
            assert [col["name"] for col in columns] == ["user_id", "ext_id"]
            asset = await get_user_asset("alice", "legacy", conn)
            assert asset and asset.user_id == "alice" and asset.data == data
            assert asset.ext_id == (None if stage == "fresh" else "gallery")
            assert asset.is_public == (stage != "fresh")
            assert asset.thumbnail_base64 == thumbnail
    finally:
        await database.engine.dispose()


@pytest.mark.anyio
async def test_image_lifecycle_and_pagination(extensions):
    ext, _ = extensions
    user = uuid4().hex
    host = _host(ext, user)
    first = await host.invoke("assets.upload", _image())
    assert first["isPublic"] is False
    lookup = {"id": first["id"]}
    assert await host.invoke("assets.get", lookup) == first
    saved = await get_user_asset(user, first["id"])
    assert saved and saved.ext_id == ext.id and saved.thumbnail_base64
    assert (await host.invoke("assets.get_data", lookup))["data"] == get_png_bytes()
    thumb = await host.invoke("assets.get_thumbnail", lookup)
    assert thumb["data"] == base64.b64decode(saved.thumbnail_base64)
    second = await host.invoke("assets.upload", {**_image(), "isPublic": True})
    assert second["isPublic"]
    ids = []
    for offset in range(2):
        page = await host.invoke("assets.list", {"limit": 1, "offset": offset})
        assert page["total"] == 2
        (item,) = page["items"]
        assert not {"data", "thumbnail_base64", "user_id", "ext_id"} & item.keys()
        ids.append(item["id"])
    assert ids == sorted([first["id"], second["id"]])
    changed = await host.invoke("assets.update", {**lookup, "name": "item"})
    assert changed["name"] == "item" and not changed["isPublic"]
    assert await host.invoke("assets.delete", lookup) == {"ok": True}
    assert not await get_user_asset(user, first["id"])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "stored, expected",
    [
        ("PNG", "image/png"),
        ("JPEG", "image/jpeg"),
        (None, "application/octet-stream"),
        ("", "application/octet-stream"),
        ("invalid!", "application/octet-stream"),
        ("YWJj", "application/octet-stream"),
    ],
)
async def test_stored_thumbnail_type(extensions, client, settings, stored, expected):
    user = uuid4().hex
    host = _host(extensions[0], user)
    settings.lnbits_asset_thumbnail_format = (
        stored if stored in ("PNG", "JPEG") else "PNG"
    )
    item = await host.invoke("assets.upload", {**_image(), "isPublic": True})
    lookup = {"id": item["id"]}
    if stored in ("PNG", "JPEG"):
        asset = await get_user_asset(user, item["id"])
        assert asset and asset.thumbnail_base64
        thumbnail = base64.b64decode(asset.thumbnail_base64)
    else:
        await db.execute(
            "UPDATE assets SET thumbnail_base64 = :thumb WHERE id = :id",
            {**lookup, "thumb": stored},
        )
        thumbnail = b"abc" if stored == "YWJj" else b""
    settings.lnbits_asset_thumbnail_format = "PNG" if stored == "JPEG" else "JPEG"
    path = f"/api/v1/assets/{item['id']}"
    core = await client.get(path + "/thumbnail")
    assert core.status_code == 200 and core.content == thumbnail
    assert core.headers["content-type"] == expected
    assert await host.invoke("assets.get_thumbnail", lookup) == {
        "mimeType": expected,
        "data": thumbnail,
    }
    original = await client.get(path + "/data")
    assert original.headers["content-type"] == "image/png"
    assert original.content == get_png_bytes()
    assert await host.invoke("assets.get_data", lookup) == {
        "mimeType": "image/png",
        "data": original.content,
    }


@pytest.mark.anyio
async def test_isolation_and_public_projection(extensions, settings):
    ext, other = extensions
    alice = uuid4().hex
    settings.lnbits_admin_users = [alice]
    owner = _host(ext, alice)
    upload = await owner.invoke("assets.upload", _image())
    lookup = {"id": upload["id"]}
    core = await _core_upload(alice)
    assert core.ext_id is None
    await _denied(owner, {"id": core.id})
    readers = [_host(ext, uuid4().hex), _host(other, alice)]
    for reader in readers:
        assert (await reader.invoke("assets.list"))["total"] == 0
        await _denied(reader, lookup)
    await owner.invoke("assets.update", {**lookup, "isPublic": True})
    public = await _core_upload(alice, public=True)
    for reader in [*readers, _host(other, None)]:
        for item in [lookup, {"id": public.id}]:
            for method in ["assets.get_data", "assets.get_thumbnail"]:
                content = await reader.invoke(method, item)
                assert content["data"] and set(content) == {"data", "mimeType"}
        for action in ["get", "update", "delete"]:
            with pytest.raises((KeyError, PermissionError)):
                await reader.invoke("assets." + action, lookup)
    await owner.invoke("assets.update", {**lookup, "isPublic": False})
    await _denied(readers[0], lookup)
    for key in ["user_id", "extId"]:
        with pytest.raises(ValueError, match="Invalid assets request"):
            await owner.invoke("assets.upload", {**_image(), key: "fake"})
        with pytest.raises(ValueError, match="Invalid assets request"):
            await owner.invoke("assets.update", {**lookup, key: "fake"})
    with pytest.raises(ValueError):
        await owner.invoke("assets.get_data", {"id": "../assets"})


@pytest.mark.anyio
async def test_private_context_and_live_permissions(extensions):
    ext, _ = extensions
    user = uuid4().hex
    owner = _host(ext, user)
    lookup = {"id": (await owner.invoke("assets.upload", _image()))["id"]}
    for ctx in [
        "event",
        "schedule",
        "websocket",
        "admin",
        "websocket-handshake",
        "user",
    ]:
        host = _host(ext, None if ctx == "user" else user, context=ctx, owner_id=user)
        await _denied(host, lookup)
        for action, args in [("upload", _image()), ("list", {})]:
            with pytest.raises(PermissionError):
                await host.invoke("assets." + action, args)
    denied = ExtensionAPIHost(ExtensionHostAPI(ext.id, [], user_id=user))
    with pytest.raises(PermissionError, match="missing permission"):
        await denied.invoke("assets.get_data", lookup)
    ext.active = False
    await update_installed_extension(ext)
    with pytest.raises(PermissionError):
        await owner.invoke("assets.list")
    assert await get_user_asset(user, lookup["id"])
    ext.active = True
    ext.permissions = []
    await update_installed_extension(ext)
    with pytest.raises(PermissionError):
        await owner.invoke("assets.delete", lookup)
    await delete_installed_extension(ext_id=ext.id)
    assert await get_user_asset(user, lookup["id"])
    config = {
        "id": ext.id,
        "name": "Replacement",
        "short_description": "Images",
        "version": "1.0.0",
        "extension_type": "wasm",
        "wasm": {"module": "extension.wasm"},
        "permissions": [{"id": "assets"}],
    }
    with pytest.raises(ValueError, match="requires permission approval"):
        validate_wasm_extension_permissions(ext, None, config)
    await create_installed_extension(ext)
    with pytest.raises(PermissionError):
        await _host(ext, user).invoke("assets.get", lookup)


@pytest.mark.anyio
@pytest.mark.parametrize("interrupt", ["stop", "timeout"])
async def test_interrupted_upload_does_not_save(
    extensions, settings, mocker, interrupt
):
    ext = extensions[0]
    user = uuid4().hex
    settings.lnbits_max_assets_per_user = 1
    settings.wasm_runtime_max_execution_ms = 1000 if interrupt == "timeout" else 0
    registry = core_app_extra.wasm_extension_registry
    registry.unregister(ext.id)
    registry.register(SimpleNamespace(id=ext.id, exports=[]))
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    validate = assets._validate_and_thumbnail

    def blocked_decode(*args):
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(6):
            raise TimeoutError("Image worker was not released.")
        return validate(*args)

    def guest(_ext, _export, _payload, api, event_loop, _id, _limits):
        upload = ExtensionAPIHost(api).invoke("assets.upload", _image())
        future = asyncio.run_coroutine_threadsafe(upload, event_loop)
        try:
            return future.result(timeout=7)
        except CancelledError:
            return {"cancelled": True}

    mocker.patch.object(assets, "_validate_and_thumbnail", blocked_decode)
    mocker.patch.object(invoke, "_invoke_wasm_extension_export_sync", guest)
    task = asyncio.create_task(
        invoke.invoke_wasm_extension_export(
            ext.id, "upload", user=SimpleNamespace(id=user)
        )
    )
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            (active,) = invocations.get_current_wasm_invocations(ext.id)
            if interrupt == "stop":
                await invocations.stop_wasm_invocation(active.id)
            assert await task == {"cancelled": True}
            finished = await get_wasm_invocation(active.id)
            assert finished and finished.status == (
                "timeout" if interrupt == "timeout" else "stopped"
            )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    async with asyncio.timeout(5):
        async with assets._image_workers, assets._image_workers:
            assert await get_user_assets_count(user) == 0
    assert await _host(ext, user).invoke("assets.upload", _image())


@pytest.fixture
async def running_host(extensions):
    ext = extensions[0]
    user = uuid4().hex
    invocation = await invocations.start_wasm_invocation(
        extension_id=ext.id, export_name="edit", user_id=user
    )
    try:
        yield _host(ext, user, invocation_id=invocation.id)
    finally:
        status = "stopped" if invocation.stop_reason else "completed"
        await invocations.finish_wasm_invocation(invocation.id, status=status)


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["upload", "update", "delete"])
@pytest.mark.parametrize("state", ["stopped", "expired"])
async def test_inactive_invocation_cannot_mutate(running_host, operation, state):
    host = running_host
    user = host.api.user_id
    item = await host.invoke("assets.upload", _image())
    request = {"id": item["id"]}
    if operation == "update":
        request.update(name="published.png", isPublic=True)
    if state == "stopped":
        await invocations.stop_wasm_invocation(host.api.invocation_id)
    else:
        host.api.storage.execution_deadline = 0
    with pytest.raises(PermissionError if state == "stopped" else TimeoutError):
        await host.invoke(
            "assets." + operation, _image() if operation == "upload" else request
        )
    saved = await get_user_asset(user, item["id"])
    assert saved and saved.name == item["name"] and not saved.is_public
    assert await get_user_assets_count(user) == 1


@pytest.mark.anyio
async def test_upload_expires_during_final_quota_check(running_host, mocker):
    check = assets.check_asset_quota

    async def expire(user_id, conn):
        await check(user_id, conn)
        running_host.api.storage.execution_deadline = 0

    mocker.patch.object(assets, "check_asset_quota", side_effect=expire)
    with pytest.raises(TimeoutError):
        await running_host.invoke("assets.upload", _image())
    assert await get_user_assets_count(running_host.api.user_id) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["upload", "update", "delete"])
async def test_response_limit_prevents_mutation(extensions, operation):
    user = uuid4().hex
    ext = extensions[0]
    limited = _host(ext, user, runtime_limits={"wasm_runtime_max_response_bytes": 1})
    if operation == "upload":
        with pytest.raises(ValueError, match="WASM response limit"):
            await limited.invoke("assets.upload", _image())
        assert await get_user_assets_count(user) == 0
        return

    original = await _host(ext, user).invoke("assets.upload", _image())
    request = {"id": original["id"]}
    if operation == "update":
        request.update(name="published.png", isPublic=True)
    with pytest.raises(ValueError, match="WASM response limit"):
        await limited.invoke("assets." + operation, request)
    saved = await get_user_asset(user, original["id"])
    assert saved and saved.name == original["name"] and not saved.is_public
    assert saved.data == get_png_bytes()


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [0, 512])
async def test_mutations_within_response_limit(running_host, limit):
    host = running_host
    user = host.api.user_id
    host.api.runtime_limits["wasm_runtime_max_response_bytes"] = limit
    item = await host.invoke("assets.upload", _image())
    lookup = {"id": item["id"]}
    updated = await host.invoke("assets.update", {**lookup, "isPublic": True})
    assert updated["isPublic"] and await host.invoke("assets.get", lookup) == updated
    assert await host.invoke("assets.delete", lookup) == {"ok": True}
    assert await get_user_assets_count(user) == 0


@pytest.mark.anyio
async def test_full_account_skips_image_processing(extensions, settings, mocker):
    user = uuid4().hex
    settings.lnbits_max_assets_per_user = 1
    await _core_upload(user)
    host = _host(extensions[0], user)
    detect = mocker.spy(assets, "detect_image_mime_type")
    thumbnail = mocker.spy(assets, "thumbnail_from_bytes")
    with pytest.raises(ValueError, match="Max upload count"):
        await host.invoke("assets.upload", _image())
    detect.assert_not_called()
    thumbnail.assert_not_called()
    settings.lnbits_assets_no_limit_users = [user]
    await host.invoke("assets.upload", _image())
    await _core_upload(user)
    assert await get_user_assets_count(user) == 3


@pytest.mark.anyio
async def test_reject_decompression_warning(extensions, monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 800)
    host = _host(extensions[0], uuid4().hex)
    with pytest.warns(Image.DecompressionBombWarning), pytest.raises(ValueError):
        await host.invoke("assets.upload", _image())
    assert (await host.invoke("assets.list"))["total"] == 0


@pytest.mark.anyio
async def test_limits_and_shared_quota(extensions, settings, monkeypatch):
    ext, other = extensions
    user = uuid4().hex
    host = _host(ext, user)
    settings.lnbits_max_assets_per_user = 3
    for changes in [
        {"data": b"not png"},
        {"mimeType": "image/jpeg"},
        {"mimeType": "text/plain"},
    ]:
        with pytest.raises(ValueError):
            await host.invoke("assets.upload", {**_image(), **changes})
    settings.lnbits_max_asset_size_mb = 0.000001
    with pytest.raises(ValueError, match="File limit"):
        await host.invoke("assets.upload", _image())
    settings.lnbits_max_asset_size_mb = 1
    limited = _host(
        ext,
        user,
        runtime_limits={
            "wasm_runtime_max_request_bytes": 1,
            "wasm_runtime_max_response_bytes": 1,
        },
    )
    with pytest.raises(ValueError, match="WASM request"):
        await limited.invoke("assets.upload", _image())
    await _core_upload(user)
    first = await host.invoke("assets.upload", _image())
    with pytest.raises(ValueError, match="WASM response"):
        await limited.invoke("assets.get_data", {"id": first["id"]})
    # All three uploads must pass the early check before any can insert.
    barrier = asyncio.Barrier(3)
    process = assets._process_image

    async def process_together(contents, content_type):
        await barrier.wait()
        return await process(contents, content_type)

    monkeypatch.setattr(assets, "_process_image", process_together)
    async with asyncio.timeout(10):
        outcomes = await asyncio.gather(
            host.invoke("assets.upload", _image()),
            _host(other, user).invoke("assets.upload", _image()),
            _core_upload(user),
            return_exceptions=True,
        )
    assert (
        sum(
            isinstance(x, ValueError) and "Max upload count" in str(x) for x in outcomes
        )
        == 2
    )
    assert await get_user_assets_count(user) == 3


@pytest.mark.anyio
async def test_uploads_with_busy_default_executor(extensions, monkeypatch):
    loop = asyncio.get_running_loop()
    run = loop.run_in_executor
    ready = threading.Barrier(3, timeout=5)
    user = uuid4().hex

    def upload():
        # Like a synchronous WASM import, hold a worker until the host replies.
        ready.wait()
        host = _host(extensions[0], user)
        future = asyncio.run_coroutine_threadsafe(
            host.invoke("assets.upload", _image()), loop
        )
        try:
            return future.result(timeout=5)
        finally:
            future.cancel()

    # Isolate the default pool for this test without replacing the app's executor.
    with ThreadPoolExecutor(max_workers=3) as pool, monkeypatch.context() as patch:
        patch.setattr(
            loop, "run_in_executor", lambda ex, fn, *args: run(ex or pool, fn, *args)
        )
        async with asyncio.timeout(10):
            results = await asyncio.gather(
                *(asyncio.to_thread(upload) for _ in range(3)), return_exceptions=True
            )
    assert all(isinstance(result, dict) for result in results), results
    assert await get_user_assets_count(user) == 3


@pytest.mark.anyio
async def test_image_capacity_survives_cancellation_and_restart(app, settings, mocker):
    loop = asyncio.get_running_loop()
    busy = asyncio.Event()
    release = threading.Event()
    workers = set()
    lock = threading.Lock()
    validate = assets._validate_and_thumbnail

    def decode(contents, content_type):
        with lock:
            workers.add(threading.current_thread())
            if len(workers) == 2:
                loop.call_soon_threadsafe(busy.set)
        if not release.wait(5):
            raise TimeoutError("Image workers were not released.")
        return validate(contents, content_type)

    def prepare():
        return assets.prepare_user_asset(
            "user", "sample.png", "image/png", get_png_bytes(), False
        )

    mocker.patch.object(assets, "_validate_and_thumbnail", decode)
    tasks = [asyncio.create_task(prepare()) for _ in range(2)]
    try:
        async with asyncio.timeout(5):
            await busy.wait()
            executor = assets._image_executor
            assert executor is not None
            submissions = mocker.spy(executor, "submit")
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            tasks.extend(asyncio.create_task(prepare()) for _ in range(3))
            await asyncio.sleep(0)
            # Even the executor queue must stay empty while both decodes run.
            submissions.assert_not_called()
            release.set()
            await asyncio.gather(*tasks[1:])
            assert len(workers) == 2
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await assets.shutdown_asset_workers()
    assert all(not worker.is_alive() for worker in workers)
    settings.lnbits_running = False
    with pytest.raises(RuntimeError, match="Asset processing stopped"):
        await prepare()
    assert assets._image_executor is None
    settings.lnbits_running = True
    assert (await prepare()).thumbnail_base64
    assert assets._image_executor is not executor


@pytest.mark.anyio
async def test_component_reads_binary_image(extensions, tmp_path):
    host = _host(extensions[0], uuid4().hex)
    asset = await host.invoke("assets.upload", _image())
    loop = asyncio.get_running_loop()
    path = tmp_path / "image.wasm"
    path.write_bytes(wat2wasm(f"""(component
      (import "lnbits:extension/assets" (instance $assets
        (type $key (record (field "id" string)))
        (export "lookup" (type $lookup (eq $key)))
        (type $blob (record (field "mime-type" string) (field "data" (list u8))))
        (export "content" (type $content (eq $blob)))
        (export "get-data" (func (param "request" $lookup) (result $content)))))
      (alias export $assets "content" (type $content))
      (export "content" (type $content))
      (alias export $assets "get-data" (func $get))
      (core module $mem
        (memory (export "memory") 2)
        (data (i32.const 16) "{asset['id']}")
        (global $heap (mut i32) (i32.const 64))
        (func (export "realloc") (param i32 i32 i32 i32) (result i32)
          global.get $heap
          global.get $heap local.get 3 i32.add global.set $heap))
      (core instance $m (instantiate $mem))
      (alias core export $m "memory" (core memory $bytes))
      (alias core export $m "realloc" (core func $realloc))
      (core func $read (canon lower (func $get) (memory $bytes) (realloc $realloc)))
      (core module $adapter
        (import "host" "read" (func $read (param i32 i32 i32)))
        (func (export "call") (result i32)
          i32.const 16 i32.const 32 i32.const 0 call $read i32.const 0))
      (core instance $guest (instantiate $adapter
        (with "host" (instance (export "read" (func $read))))))
      (func (export "call") (result $content)
        (canon lift (core func $guest "call") (memory $bytes))))"""))

    def read():
        config = Config()
        config.wasm_component_model = True
        engine = Engine(config)
        store = Store(engine)
        linker = component.Linker(engine)
        add_extension_host_imports(linker, host, loop)
        instance = linker.instantiate(
            store, component.Component.from_file(engine, path)
        )
        call = instance.get_func(store, "call")
        assert call
        result = call(store)
        call.post_return(store)
        return result.data

    assert await asyncio.to_thread(read) == get_png_bytes()


def test_contract():
    contract = extension_api_contract()["methods"]
    assert isinstance(contract, list)
    methods = [m for m in contract if m["namespace"] == "assets"]
    assert len(methods) == 7
    generate = run_path(
        str(Path(__file__).parents[2] / "tools/codegen/extension_sdk_typescript.py")
    )["generate_typescript_sdk"]
    sdk = generate(method_ids=[m["id"] for m in methods])
    assert "data: Uint8Array" in sdk
    for m in methods:
        assert m["required_permission"] == m["host_interface"] == "assets"
        assert m["require_auth"] == (
            m["id"] not in {"assets.get_data", "assets.get_thumbnail"}
        )


async def _denied(host, lookup):
    for action in ["get", "get_data", "get_thumbnail", "update", "delete"]:
        with pytest.raises((KeyError, PermissionError)):
            await host.invoke("assets." + action, lookup)


def _host(ext, user, **kwargs):
    return ExtensionAPIHost(
        ExtensionHostAPI(ext.id, ["assets"], user_id=user, **kwargs)
    )


def _image():
    return {"name": "test.png", "mimeType": "image/png", "data": get_png_bytes()}


async def _core_upload(user, public=False):
    return await create_user_asset(
        user,
        make_upload_file(
            get_png_bytes(), filename="test.png", content_type="image/png"
        ),
        public,
    )
