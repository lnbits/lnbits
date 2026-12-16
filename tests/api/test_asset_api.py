import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import AsyncClient
from wasmtime import wat2wasm

from lnbits.core.crud.assets import get_user_asset
from lnbits.core.crud.extensions import (
    create_installed_extension,
    delete_installed_extension,
    update_installed_extension,
)
from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import ExtensionPermission
from lnbits.core.services.assets import create_user_asset
from lnbits.core.wasm_ext.routes.asset_bridge import asset_bridge_token
from lnbits.core.wasm_ext.wasm.loader import load_wasm_extension
from tests.helpers import (
    get_png_bytes,
    get_user_token_headers,
    make_installable_extension,
    make_upload_file,
)


@pytest.mark.anyio
async def test_asset_api_upload_list_update_and_delete(
    client: AsyncClient,
    user_headers_from: dict[str, str],
):
    payload = get_png_bytes()
    upload = await client.post(
        "/api/v1/assets?public_asset=false&ext_id=forged",
        headers={"Authorization": user_headers_from["Authorization"]},
        files={"file": ("note.png", payload, "image/png")},
    )
    assert upload.status_code == 200
    asset = upload.json()
    assert asset["name"] == "note.png"
    assert asset["ext_id"] is None
    assert asset["is_public"] is False

    page = await client.get("/api/v1/assets/paginated", headers=user_headers_from)
    assert page.status_code == 200
    assert any(item["id"] == asset["id"] for item in page.json()["data"])

    info = await client.get(f"/api/v1/assets/{asset['id']}", headers=user_headers_from)
    assert info.status_code == 200
    assert info.json()["name"] == "note.png"

    data = await client.get(
        f"/api/v1/assets/{asset['id']}/data", headers=user_headers_from
    )
    assert data.status_code == 200
    assert data.content == payload
    assert data.headers["content-type"] == "image/png"
    assert data.headers["content-disposition"] == 'inline; filename="note.png"'
    assert data.headers["x-content-type-options"] == "nosniff"
    assert data.headers["content-security-policy"].startswith("sandbox")

    updated = await client.put(
        f"/api/v1/assets/{asset['id']}",
        headers=user_headers_from,
        json={"name": "renamed.png", "is_public": True, "ext_id": "forged"},
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "renamed.png"
    assert updated.json()["ext_id"] is None
    assert updated.json()["is_public"] is True

    public_data = await client.get(f"/api/v1/assets/{asset['id']}/data")
    assert public_data.status_code == 200
    assert public_data.content == payload

    deleted = await client.delete(
        f"/api/v1/assets/{asset['id']}", headers=user_headers_from
    )
    assert deleted.status_code == 200
    assert deleted.json()["success"] is True

    missing = await client.get(
        f"/api/v1/assets/{asset['id']}", headers=user_headers_from
    )
    assert missing.status_code == 404


@pytest.mark.anyio
async def test_asset_api_enforces_visibility_and_supports_admin_updates(
    client: AsyncClient,
    from_user,
    to_user,
    superuser_token: str,
):
    private_asset = await create_user_asset(
        from_user.id,
        make_upload_file(
            get_png_bytes(),
            filename=f"private_{uuid4().hex[:8]}.png",
            content_type="image/png",
        ),
        is_public=False,
    )
    other_user_headers = await get_user_token_headers(client, to_user.id)

    anonymous = await client.get(f"/api/v1/assets/{private_asset.id}/data")
    assert anonymous.status_code == 404

    wrong_user = await client.get(
        f"/api/v1/assets/{private_asset.id}/data", headers=other_user_headers
    )
    assert wrong_user.status_code == 404

    admin_updated = await client.put(
        f"/api/v1/assets/{private_asset.id}",
        headers={"Authorization": f"Bearer {superuser_token}"},
        json={"is_public": True, "name": "admin-visible.png"},
    )
    assert admin_updated.status_code == 200
    assert admin_updated.json()["is_public"] is True
    assert admin_updated.json()["name"] == "admin-visible.png"

    image_data = await client.get(f"/api/v1/assets/{private_asset.id}/data")
    assert image_data.status_code == 200
    assert image_data.headers["content-type"] == "image/png"
    assert image_data.headers["content-disposition"] == (
        'inline; filename="admin-visible.png"'
    )
    assert image_data.headers["x-content-type-options"] == "nosniff"

    thumbnail = await client.get(f"/api/v1/assets/{private_asset.id}/thumbnail")
    assert thumbnail.status_code == 200
    assert thumbnail.content
    assert thumbnail.headers["content-type"] == "image/png"
    assert thumbnail.headers["content-disposition"] == (
        'inline; filename="admin-visible.png"'
    )


@pytest.mark.anyio
async def test_asset_api_blocks_non_image_uploads(
    client: AsyncClient,
    user_headers_from: dict[str, str],
):
    payload = (
        b'<?xml version="1.0"?>'
        b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
        b'<xsl:template match="/">'
        b"<script>alert(1)</script>"
        b"</xsl:template>"
        b"</xsl:stylesheet>"
    )

    blocked = await client.post(
        "/api/v1/assets",
        headers={"Authorization": user_headers_from["Authorization"]},
        files={"file": ("payload.xsl", payload, "text/xml")},
    )

    assert blocked.status_code == 400
    assert blocked.json()["detail"] == "File type 'text/xml' not allowed."


@pytest.mark.anyio
async def test_asset_api_validates_uploads_and_missing_assets(
    client: AsyncClient,
    to_user,
    user_headers_from: dict[str, str],
):
    invalid = await client.post(
        "/api/v1/assets",
        headers={"Authorization": user_headers_from["Authorization"]},
        files={"file": ("payload.exe", b"boom", "application/x-msdownload")},
    )
    assert invalid.status_code == 400
    assert "not allowed" in invalid.json()["detail"]

    fake_image_headers = await get_user_token_headers(client, to_user.id)
    fake_image = await client.post(
        "/api/v1/assets",
        headers={"Authorization": fake_image_headers["Authorization"]},
        files={"file": ("fake.png", b"<root></root>", "image/png")},
    )
    assert fake_image.status_code == 400
    assert "does not match declared file type" in fake_image.json()["detail"]

    missing = await client.delete(
        f"/api/v1/assets/{uuid4().hex}",
        headers=user_headers_from,
    )
    assert missing.status_code == 404

    missing_thumb = await client.get(f"/api/v1/assets/{uuid4().hex}/thumbnail")
    assert missing_thumb.status_code == 404

    stored = await create_user_asset(
        "missing-user-check",
        make_upload_file(
            get_png_bytes(), filename="content.png", content_type="image/png"
        ),
        is_public=True,
    )
    fetched = await get_user_asset("missing-user-check", stored.id)
    assert fetched is not None


@pytest.mark.anyio
async def test_wasm_asset_bridge(
    client, user_headers_from, from_user, to_user, settings, tmp_path, monkeypatch
):
    settings.lnbits_extensions_deactivate_all = False
    ext = make_installable_extension("imagebridge")
    ext.permissions = [ExtensionPermission(id="assets")]
    await create_installed_extension(ext)
    registry = core_app_extra.wasm_extension_registry
    manifest = {
        "id": ext.id,
        "name": ext.name,
        "short_description": "Images",
        "version": "1.0.0",
        "extension_type": "wasm",
        "wasm": {"module": "gallery.wasm"},
        "permissions": [{"id": "assets"}],
    }
    (tmp_path / "config.json").write_text(json.dumps(manifest))
    (tmp_path / "gallery.wasm").write_bytes(wat2wasm("(component)"))
    extension = load_wasm_extension(ext.id, tmp_path)
    registry.register(extension)
    base = "/api/v1/wasm-assets"
    header = "X-LNbits-Asset-Frame"
    private = {
        "Authorization": user_headers_from["Authorization"],
        header: asset_bridge_token(extension, from_user.id),
    }
    public = {**private, header: asset_bridge_token(extension, None)}
    try:
        for body, expected in [
            (b"[]", 400),
            (b'"image"', 400),
            (b"null", 400),
            (b"{", 400),
            (b'{"limit":0}', 400),
            (b"{}" + b" " * 4095, 413),
            (b"{}" + b" " * 4094, 200),
        ]:
            response = await client.post(
                base + "/list",
                headers={**private, "Content-Type": "application/json"},
                content=body,
            )
            assert response.status_code == expected

        # Keep the authenticated session even on a public page.
        payload = get_png_bytes() + bytes(1024 * 1024)
        files = {"file": ("sample.png", payload, "image/png")}
        upload = await client.post(
            base + "/upload?ext_id=forged", headers=private, files=files
        )
        assert upload.status_code == 200
        item = upload.json()
        lookup = {"id": item["id"]}
        assert not item["is_public"] and "data" not in item
        asset = await get_user_asset(from_user.id, item["id"])
        assert asset and asset.ext_id == ext.id
        with monkeypatch.context() as patch:
            patch.setattr(settings, "lnbits_max_assets_per_user", 1)
            read = AsyncMock(return_value=payload)
            patch.setattr("starlette.datastructures.UploadFile.read", read)
            blocked = await client.post(base + "/upload", headers=private, files=files)
            assert blocked.status_code == 400
            assert "Max upload count" in blocked.json()["detail"]
            read.assert_not_awaited()
        assert (
            await client.post(base + "/get_data", headers=private, json=lookup)
        ).content == payload
        for action in ["get_data", "get_thumbnail"]:
            response = await client.post(
                base + "/" + action, headers=public, json=lookup
            )
            assert response.status_code == 404
        for action in ["list", "get", "delete", "update"]:
            response = await client.post(
                base + "/" + action,
                headers=public,
                json={} if action == "list" else lookup,
            )
            assert response.status_code == 403
        assert (
            await client.post(base + "/upload", headers=public, files=files)
        ).status_code == 403
        other = await get_user_token_headers(client, to_user.id)
        wrong = {**other, header: private[header]}
        assert (
            await client.post(base + "/list", headers=wrong, json={})
        ).status_code == 403
        assert (
            await client.post(
                base + "/list", headers={**private, header: "forged"}, json={}
            )
        ).status_code == 403
        forged = {**lookup, "ext_id": "forged", "user_id": to_user.id}
        assert (
            await client.post(base + "/update", headers=private, json=forged)
        ).status_code == 400
        updated = await client.post(
            base + "/update", headers=private, json={**lookup, "is_public": True}
        )
        assert updated.json()["is_public"]
        response = await client.post(
            base + "/get_thumbnail", headers=public, json=lookup
        )
        assert response.content.startswith(b"\x89PNG")
        ext.permissions = []
        await update_installed_extension(ext)
        for headers in [public, private]:
            response = await client.post(
                base + "/get_data", headers=headers, json=lookup
            )
            assert response.status_code == 403
        # A new registration cannot revive a previous frame's binding.
        registry.unregister(ext.id)
        registry.register(load_wasm_extension(ext.id, tmp_path))
        ext.permissions = [ExtensionPermission(id="assets")]
        await update_installed_extension(ext)
        assert (
            await client.post(base + "/get", headers=private, json=lookup)
        ).status_code == 403
        # Core access survives revocation.
        url = "/api/v1/assets/" + item["id"]
        core = await client.get(url, headers=user_headers_from)
        assert core.json()["ext_id"] == ext.id
        assert (await client.delete(url, headers=user_headers_from)).status_code == 200
    finally:
        registry.unregister(ext.id)
        await delete_installed_extension(ext_id=ext.id)
