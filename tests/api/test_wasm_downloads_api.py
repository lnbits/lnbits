import json
import zipfile
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from wasmtime import wat2wasm

from lnbits.core.crud.extensions import (
    create_installed_extension,
    delete_installed_extension,
    update_installed_extension,
)
from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import ExtensionPermission, UserExtension
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.routes.api import register_wasm_extension_api_routes
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.loader import load_wasm_extension
from lnbits.helpers import sha256s
from tests.helpers import make_installable_extension


@pytest.mark.anyio
async def test_packaged_download_routes(
    tmp_path, settings, mocker, user_headers_from, http_client, from_user, to_user
):
    login = await http_client.post("/api/v1/auth/usr", json={"usr": to_user.id})
    other = login.json()["access_token"]
    settings.lnbits_data_folder = str(tmp_path)
    settings.lnbits_wasm_extensions_path = str(tmp_path / "extensions")
    settings.lnbits_extensions_deactivate_all = False
    ext = make_installable_extension(f"export_{uuid4().hex[:8]}")
    _package(ext)
    ext.extract_wasm_archive()
    extension = load_wasm_extension(ext.id)
    ext.permissions = validate_wasm_extension_permissions(
        ext, [ExtensionPermission(id="ext.download")], extension.config
    )
    settings.lnbits_installed_extensions_ids.add(ext.id)
    enabled = {from_user.id}
    mocker.patch(
        "lnbits.decorators.get_user_extension",
        side_effect=lambda user_id, ext_id, conn=None: (
            UserExtension(user=user_id, extension=ext_id, active=True)
            if user_id in enabled and ext_id == ext.id
            else None
        ),
    )
    run = mocker.spy(invoke, "_invoke_wasm_extension_export_sync")
    app = FastAPI()
    register_wasm_extension_api_routes(app, extension)
    await create_installed_extension(ext)
    core_app_extra.wasm_extension_registry.register(extension)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=f"http://test/api/v1/ext/{ext.id}/",
        ) as client:
            public = await client.get("public")
            assert public.status_code == 200 and public.content == b"public"
            assert (
                public.headers["content-disposition"] == 'attachment; filename="a.txt"'
            )
            assert (await client.get("private")).status_code == 401
            denied = await client.get(
                "private", headers={"Authorization": f"Bearer {other}"}
            )
            assert denied.status_code == 403
            assert "content-disposition" not in denied.headers
            assert run.call_count == 1
            enabled.add(to_user.id)
            second = await client.get(
                "private",
                params={"owner_id": sha256s(from_user.id)},
                headers={"Authorization": f"Bearer {other}"},
            )
            assert second.status_code == 200
            assert run.call_args.args[3].owner_id == sha256s(to_user.id)
            private = await client.get("private", headers=user_headers_from)
            assert private.status_code == 200 and private.content == b"private"
            assert run.call_args.args[3].owner_id == sha256s(from_user.id)
            assert (
                private.headers["content-disposition"]
                == public.headers["content-disposition"]
            )
            client.cookies.set(
                "cookie_access_token", user_headers_from["Authorization"].split()[1]
            )
            assert (await client.get("private")).content == b"private"
            assert (await client.get("public")).content == b"public"
            assert run.call_args.args[3].owner_id is None

            ext.wasm_runtime_limits = {"wasm_runtime_max_response_bytes": 64}
            await update_installed_extension(ext)
            oversized = await client.get("private")
            assert oversized.status_code == 400
            assert "response is too large" in oversized.json()["detail"]
            assert "content-disposition" not in oversized.headers

            ext.wasm_runtime_limits = {}
            ext.permissions = []
            await update_installed_extension(ext)
            for path in ["private", "public"]:
                denied = await client.get(path)
                assert denied.status_code == 403
                assert "content-disposition" not in denied.headers
            legacy = await client.get("legacy")
            assert legacy.json()["download"]["filename"] == "a.txt"
            assert "content-disposition" not in legacy.headers
    finally:
        core_app_extra.wasm_extension_registry.unregister(ext.id)
        await delete_installed_extension(ext_id=ext.id)


def _package(ext):
    config = {
        "id": ext.id,
        "name": ext.name,
        "short_description": "Test attachment routes",
        "version": ext.version,
        "extension_type": "wasm",
        "permissions": [{"id": "ext.download"}],
        "wasm": {
            "module": "export.wasm",
            "exports": [
                {"name": "public", "visibility": "public"},
                {"name": "private", "visibility": "authenticated"},
            ],
        },
        "api_routes": [
            {
                "path": f"/{name}",
                "method": "GET",
                "auth": "user" if name == "private" else "public",
                "export": "private" if name == "private" else "public",
                "response_mode": "json" if name == "legacy" else "http",
            }
            for name in ("public", "private", "legacy")
        ],
    }
    # Two real string -> string exports. Keep fixed output away from the
    # input allocation so the caller cannot overwrite the fixture's response.
    functions = ""
    exports = ""
    for offset, name in [(64, "public"), (512, "private")]:
        result = json.dumps(
            {
                "status": 200,
                "download": {
                    "filename": "a.txt",
                    "content_type": "text/plain",
                    "encoding": "utf-8",
                },
                "body": name,
            }
        )
        functions += f"""
            (data (i32.const {offset}) {json.dumps(result)})
            (func (export "{name}") (param i32 i32) (result i32)
                i32.const 0 i32.const {offset} i32.store
                i32.const 4 i32.const {len(result)} i32.store
                i32.const 0)"""
        exports += f"""
            (func (export "{name}") (param "input" string) (result string)
                (canon lift (core func $i "{name}") (memory (core memory $i "memory"))
                    (realloc (core func $i "realloc"))))"""
    component = wat2wasm(f"""(component
        (core module $m
            (memory (export "memory") 1)
            (func (export "realloc") (param i32 i32 i32 i32) (result i32)
                i32.const 1024)
            {functions})
        (core instance $i (instantiate $m))
        {exports})""")
    with zipfile.ZipFile(ext.zip_path, "w") as archive:
        archive.writestr("demo/config.json", json.dumps(config))
        archive.writestr("demo/export.wasm", component)
