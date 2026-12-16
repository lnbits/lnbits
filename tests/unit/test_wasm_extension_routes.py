from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from lnbits.core.models.extensions import ExtensionPermission, UserExtension
from lnbits.core.models.users import Account
from lnbits.core.wasm_ext.api.permissions import validate_extension_permissions
from lnbits.core.wasm_ext.routes.api import (
    WasmRequestBodyTooLargeError,
    WasmRoutePayload,
    _read_api_payload,
    _read_json_object_with_size,
    _wasm_extension_api_export,
    _wasm_route_context,
    register_wasm_extension_api_routes,
    unregister_wasm_extension_api_routes,
)
from lnbits.core.wasm_ext.routes.assets import (
    WASM_EXTENSION_STATIC_MIME_TYPES,
    _reject_html_like_wasm_static_asset,
    _wasm_extension_core_asset_response,
)
from lnbits.core.wasm_ext.routes.register import _format_wasm_extension_size
from lnbits.core.wasm_ext.routes.response import wasm_http_response
from lnbits.core.wasm_ext.routes.security import (
    consume_wasm_extension_frame_token,
    wasm_extension_frame_csp,
    wasm_extension_frame_url,
)
from lnbits.core.wasm_ext.routes.ui import (
    _match_wasm_extension_ui_route,
    _wasm_extension_bridge_api_routes,
    _wasm_extension_entrypoint,
    register_wasm_extension_ui_routes,
    unregister_wasm_extension_ui_routes,
)
from lnbits.core.wasm_ext.wasm.config import parse_wasm_extension_config
from lnbits.core.wasm_ext.wasm.loader import WasmExtension
from lnbits.decorators import check_access_token, check_account_exists
from lnbits.exceptions import register_exception_handlers


@pytest.mark.parametrize(
    ("size_bytes", "formatted_size"),
    [
        (128_235, "128.24 KB"),
        (1_000_000, "1.00 MB"),
        (12_823_598, "12.82 MB"),
    ],
)
def test_format_wasm_extension_size(size_bytes: int, formatted_size: str):
    assert _format_wasm_extension_size(size_bytes) == formatted_size


@pytest.mark.anyio
async def test_wasm_json_reader_rejects_large_content_length_without_reading():
    request = _FakeRequest([b"{}"], content_length="11")

    with pytest.raises(WasmRequestBodyTooLargeError, match="11 bytes"):
        await _read_json_object_with_size(cast(Request, request), max_body_bytes=10)

    assert request.stream_started is False


@pytest.mark.anyio
async def test_wasm_json_reader_rejects_large_stream_without_content_length():
    request = _FakeRequest([b'{"value":"', b"x" * 20, b'"}'])

    with pytest.raises(WasmRequestBodyTooLargeError):
        await _read_json_object_with_size(cast(Request, request), max_body_bytes=16)

    assert request.stream_started is True


@pytest.mark.anyio
async def test_wasm_api_payload_records_actual_body_bytes():
    body = b'{"amount":21}'
    request = _FakeRequest(
        [body],
        path_params={"invoice_id": "abc"},
        query_params={"include_paid": "true"},
    )

    payload = await _read_api_payload(
        cast(Request, request),
        {"invoice_id": "invoiceId"},
        max_body_bytes=100,
    )

    assert payload.data == {
        "invoiceId": "abc",
        "includePaid": "true",
        "amount": 21,
    }
    assert payload.request_bytes == len(body)


def test_wasm_api_export_visibility_is_enforced(tmp_path: Path):
    extension = _wasm_extension(tmp_path)

    assert _wasm_extension_api_export(extension, "render") == "render"
    assert _wasm_extension_api_export(extension, "private_render") == "private_render"
    with pytest.raises(PermissionError, match="not callable over HTTP"):
        _wasm_extension_api_export(extension, "on_invoice_paid")
    with pytest.raises(KeyError, match="has no export"):
        _wasm_extension_api_export(extension, "missing")


def test_wasm_ui_entrypoint_rejects_escape_static_and_non_html(tmp_path: Path):
    extension = _wasm_extension(tmp_path)
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "index.txt").write_text("text", encoding="utf-8")
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "index.html").write_text("<html></html>", encoding="utf-8")

    assert (
        _wasm_extension_entrypoint(extension, "index.html")
        == (tmp_path / "index.html").resolve()
    )
    with pytest.raises(ValueError, match="escapes extension root"):
        _wasm_extension_entrypoint(extension, "../outside.html")
    with pytest.raises(ValueError, match="must not be inside the static"):
        _wasm_extension_entrypoint(extension, "static/index.html")
    with pytest.raises(ValueError, match="must be an HTML file"):
        _wasm_extension_entrypoint(extension, "index.txt")


def test_wasm_frame_token_is_one_time_and_user_bound(tmp_path: Path):
    extension = _wasm_extension(tmp_path)
    frame_path = "/ext-frame/demoext/0"
    frame_url = wasm_extension_frame_url(extension, frame_path, "user-1")
    token = frame_url.split("frame_token=", 1)[1]

    with pytest.raises(HTTPException) as wrong_user:
        consume_wasm_extension_frame_token(
            _request_with_query(token),
            extension,
            frame_path,
            "user-2",
        )
    assert wrong_user.value.status_code == 404

    consume_wasm_extension_frame_token(
        _request_with_query(token),
        extension,
        frame_path,
        "user-1",
    )
    with pytest.raises(HTTPException) as reused:
        consume_wasm_extension_frame_token(
            _request_with_query(token),
            extension,
            frame_path,
            "user-1",
        )
    assert reused.value.status_code == 404


def test_wasm_frame_csp_is_locked_to_extension_assets(tmp_path: Path):
    csp = wasm_extension_frame_csp(
        _request_with_query("token"),
        _wasm_extension(tmp_path),
    )

    assert "sandbox allow-scripts" in csp
    assert "default-src 'none'" in csp
    assert "connect-src 'none'" in csp
    assert "frame-ancestors 'self'" in csp
    assert "http://testserver/ext-assets/demoext/" in csp


@pytest.mark.parametrize("auth", ["user", "admin"])
def test_wasm_private_ui_routes_cannot_hide_header(tmp_path: Path, auth: str):
    route = {"path": "/demo", "entrypoint": "index.html", "auth": auth}
    with pytest.raises(ValueError, match="hide_header"):
        _wasm_extension(tmp_path, ui_routes=[{**route, "hide_header": True}])


@pytest.mark.parametrize("hide_header", ["true", 1, None])
def test_wasm_ui_route_requires_boolean_hide_header(tmp_path: Path, hide_header):
    route = {"path": "/demo", "entrypoint": "index.html", "auth": "public"}
    with pytest.raises(ValueError, match="hide_header"):
        _wasm_extension(tmp_path, ui_routes=[{**route, "hide_header": hide_header}])


def test_wasm_header_visibility_is_scoped_to_the_public_route(tmp_path, mocker):
    route = {"entrypoint": "index.html", "auth": "public"}
    routes = [
        {**route, "path": "/demo/board/{id}", "hide_header": True},
        {**route, "path": "/demo/info"},
    ]
    extension = _wasm_extension(tmp_path, ui_routes=routes)
    (tmp_path / "index.html").write_text("<html></html>")
    app = FastAPI()
    register_wasm_extension_ui_routes(app, extension)
    app.dependency_overrides[check_access_token] = lambda: None
    mocker.patch("lnbits.core.wasm_ext.routes.ui.optional_user_id", return_value=None)
    mocker.patch(
        "lnbits.core.wasm_ext.routes.ui._wasm_extension_granted_permission_ids",
        return_value=set(),
    )
    with TestClient(app) as client:
        for path, hidden in [("/ext/demo/board/42", True), ("/ext/demo/info", False)]:
            page = client.get(path, params={"hide_header": "true"})
            assert page.status_code == 200
            assert ("window.g.hideWasmHeader = true" in page.text) is hidden
            frame = client.post(
                "/api/v1/ext/demoext/_ui/frame",
                json={"path": path, "query": {"hide_header": "true"}},
            )
            assert frame.status_code == 200
            assert frame.json()["hideHeader"] is hidden


@pytest.mark.parametrize(
    ("grant", "enabled"),
    [(None, False), ("ui.camera.scan_qr", False), ("ui.camera.preview", True)],
)
def test_wasm_camera_preview_requires_route_and_grant(tmp_path, mocker, grant, enabled):
    route = {"entrypoint": "index.html", "auth": "public"}
    routes = [
        {**route, "path": "/demo/live", "camera_preview": True},
        {**route, "path": "/demo/info"},
    ]
    (tmp_path / "index.html").write_text("<html></html>")
    app = FastAPI()
    register_exception_handlers(app)
    register_wasm_extension_ui_routes(app, _wasm_extension(tmp_path, ui_routes=routes))
    app.dependency_overrides[check_access_token] = lambda: None
    mocker.patch("lnbits.core.wasm_ext.routes.ui.optional_user_id", return_value=None)
    permissions = [ExtensionPermission(id=grant)] if grant else []
    mocker.patch(
        "lnbits.core.wasm_ext.routes.ui.get_installed_extension",
        return_value=mocker.Mock(
            permissions=validate_extension_permissions("demoext", permissions)
        ),
    )
    with TestClient(app) as client:
        for path, preview in [("/ext/demo/live", enabled), ("/ext/demo/info", False)]:
            config = client.post(
                "/api/v1/ext/demoext/_ui/frame",
                json={"path": path, "query": {"camera_preview": True}},
            ).json()
            assert config["cameraPreview"] is preview
            frame = client.get(config["frameUrl"])
            assert frame.status_code == 200
            assert "camera=(), microphone=()" in frame.headers["Permissions-Policy"]
            reused = client.get(config["frameUrl"], headers={"accept": "text/html"})
            assert reused.status_code == 404
            assert reused.headers["content-type"] == "application/json"


@pytest.mark.parametrize(
    ("ui_changes", "api_changes"),
    [
        ({"auth": "user"}, {}),
        ({"auth": "admin"}, {}),
        ({"path": "/other/{item_id}"}, {}),
        ({"web_manifest": "https://example.com/manifest"}, {}),
        ({"web_manifest": "/missing/{item_id}"}, {}),
        ({"web_manifest": True}, {}),
        ({"path": "/demoext/{other_id}"}, {}),
        ({"path": "/demoext/../{item_id}"}, {}),
        ({"path": "/demoext/{item_id:path}"}, {}),
        ({}, {"method": "POST"}),
        ({}, {"auth": "user"}),
        ({}, {"auth": "admin"}),
        ({}, {"export": "private_render"}),
        ({}, {"export": "on_invoice_paid"}),
        ({}, {"response_mode": "http"}),
    ],
)
def test_wasm_manifest_requires_a_matching_public_get(
    tmp_path, ui_changes, api_changes
):
    ui = {
        "path": "/demoext/{item_id}",
        "entrypoint": "index.html",
        "auth": "public",
        "web_manifest": "/manifest/{item_id}",
    }
    api = {
        "path": "/manifest/{item_id}",
        "method": "GET",
        "auth": "public",
        "export": "render",
    }
    with pytest.raises(ValueError, match="web_manifest"):
        _wasm_extension(
            tmp_path, ui_routes=[ui | ui_changes], api_routes=[api | api_changes]
        )


@pytest.fixture
def manifest_app(tmp_path, mocker):
    ui = {"entrypoint": "index.html", "auth": "public"}
    metadata = "/manifest/{shop_id}/{tag}"
    extension = _wasm_extension(
        tmp_path,
        ui_routes=[
            {**ui, "path": "/demoext/{shop_id}/{tag}", "web_manifest": metadata},
            {**ui, "path": "/demoext/about"},
        ],
        api_routes=[
            {
                "path": metadata,
                "method": "GET",
                "auth": "public",
                "export": "render",
                "path_params": {"shop_id": "shop"},
                "ownerContext": {"table": "shops", "idParam": "shop"},
            }
        ],
    )
    (tmp_path / "index.html").write_text("<html></html>")
    app = FastAPI()
    register_wasm_extension_ui_routes(app, extension)
    register_wasm_extension_api_routes(app, extension)
    mocker.patch(
        "lnbits.core.wasm_ext.routes.api.get_wasm_runtime_limits_for_extension",
        return_value={"wasm_runtime_max_request_bytes": 1024},
    )
    mocker.patch(
        "lnbits.core.wasm_ext.routes.api.storage_get_row_owner_id", return_value="owner"
    )
    invoke = mocker.patch(
        "lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export"
    )
    return app, invoke


def test_wasm_frame_config_only_enables_manifests_on_opted_in_routes(
    manifest_app, mocker
):
    app, _ = manifest_app
    app.dependency_overrides[check_access_token] = lambda: None
    mocker.patch("lnbits.core.wasm_ext.routes.ui.optional_user_id", return_value=None)
    mocker.patch(
        "lnbits.core.wasm_ext.routes.ui._wasm_extension_granted_permission_ids",
        return_value=set(),
    )
    with TestClient(app) as client:
        for path, enabled in [
            ("/ext/demoext/42/coffee", True),
            ("/ext/demoext/42/coffee/", True),
            ("/ext/demoext/about", False),
        ]:
            response = client.post(
                "/api/v1/ext/demoext/_ui/frame",
                json={"path": path, "query": {"web_manifest": "https://example.com"}},
            )
            assert response.status_code == 200
            assert response.json()["webManifest"] is enabled


def test_wasm_manifest_rejects_bad_paths_and_invalid_metadata(manifest_app):
    app, invoke = manifest_app
    with TestClient(app) as client:
        for prefix in ("ext", "ext-manifest"):
            for tag in ("%2E%2E", "%5Cother"):
                assert client.get(f"/{prefix}/demoext/42/{tag}").status_code == 400
        invoke.assert_not_awaited()
        invoke.return_value = {"name": "Shop", "icons": [], "secret": "private"}
        response = client.get("/ext-manifest/demoext/42/sale")
        assert response.status_code == 500
        assert "private" not in response.text


def test_wasm_manifest_scope_separates_resources_with_shared_prefixes(manifest_app):
    app, invoke = manifest_app
    invoke.return_value = {
        "name": "Shop reviews",
        "icons": [{"src": "/ext-assets/demoext/icon.png", "sizes": "192x192"}],
        "shortcuts": [{"name": "Reviews"}],
    }
    with TestClient(app, follow_redirects=False) as client:
        for tag in ("42", "420", "421", "42-other"):
            page = f"/ext/demoext/shop/{tag}"
            manifest = f"/ext-manifest/demoext/shop/{tag}"
            data = client.get(manifest).json()
            assert data["id"] == page
            assert data["start_url"] == data["scope"] == f"{page}/"
            assert data["shortcuts"][0]["url"] == data["start_url"]
            for path in (page, data["start_url"]):
                response = client.get(path)
                assert response.status_code == 200
                assert f'rel="manifest" href="{manifest}"' in response.text
        scope = client.get("/ext-manifest/demoext/shop/42").json()["scope"]
        for sibling in ("420", "421", "42-other"):
            assert not f"/ext/demoext/shop/{sibling}/".startswith(scope)
        unregister_wasm_extension_ui_routes(app, "demoext")
        assert client.get("/ext/demoext/shop/42/").status_code == 404


@pytest.mark.parametrize("featured_first", [False, True])
@pytest.mark.parametrize("featured_manifest", [False, True])
def test_wasm_manifest_follows_ui_precedence(
    tmp_path, mocker, featured_first, featured_manifest
):
    ui = {"entrypoint": "index.html", "auth": "public"}
    featured = {**ui, "path": "/demoext/featured"}
    if featured_manifest:
        featured["web_manifest"] = "/manifest-featured"
    api = {"method": "GET", "auth": "public"}
    sources = [
        {**api, "path": "/manifest/{id}", "export": "render"},
        {**api, "path": "/manifest-featured", "export": "featured"},
    ]
    extension = _wasm_extension(
        tmp_path,
        ui_routes=[
            featured,
            {**ui, "path": "/demoext/manage", "auth": "user"},
            {**ui, "path": "/demoext/{id}", "web_manifest": "/manifest/{id}"},
        ],
        api_routes=sources[::-1] if featured_first else sources,
        extra_exports=[{"name": "featured", "visibility": "public"}],
    )
    (tmp_path / "index.html").write_text("<html></html>")
    app = FastAPI()
    register_wasm_extension_ui_routes(app, extension)
    register_wasm_extension_api_routes(app, extension)
    mocker.patch(
        "lnbits.core.wasm_ext.routes.api.get_wasm_runtime_limits_for_extension",
        return_value={"wasm_runtime_max_request_bytes": 1024},
    )
    invoke = mocker.patch(
        "lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export",
        return_value={
            "name": "Demo",
            "icons": [{"src": "/ext-assets/demoext/icon.png", "sizes": "192x192"}],
        },
    )
    path = "/ext-manifest/demoext/featured"
    with TestClient(app) as client:
        assert client.get("/ext-manifest/demoext/manage").status_code == 404
        invoke.assert_not_awaited()
        for page_path in ("/ext/demoext/featured", "/ext/demoext/featured/"):
            page = client.get(page_path)
            assert page.status_code == 200
            assert ('rel="manifest"' in page.text) is featured_manifest
        response = client.get(path)
        if featured_manifest:
            assert response.status_code == 200
            assert invoke.await_args.args == ("demoext", "featured", {})
        else:
            assert response.status_code == 404
            invoke.assert_not_awaited()
        assert client.get("/ext-manifest/demoext/42").status_code == 200
        assert invoke.await_args.args == ("demoext", "render", {"id": "42"})
        assert client.get("/api/v1/ext/demoext/manifest/featured").status_code == 200
        assert invoke.await_args.args == ("demoext", "render", {"id": "featured"})

        register_wasm_extension_api_routes(app, _wasm_extension(tmp_path))
        assert _matching_routes(app, path, "GET") == []
        assert _matching_routes(app, "/ext-manifest/demoext/manage", "GET") == []
        assert client.get(path).status_code == 404
        assert client.get("/ext-manifest/demoext/42").status_code == 404


def test_wasm_public_manifest_is_bound_to_the_page(manifest_app):
    app, invoke = manifest_app
    icon = "/ext-assets/demoext/assets/shop.png"
    invoke.return_value = {
        "name": "Shop reviews",
        "icons": [{"src": icon, "sizes": "512x512", "type": "text/html"}],
        "theme_color": "#123456",
        "start_url": "/admin",
        "scope": "/",
        "id": "/wallet",
        "shortcuts": [{"name": "Shop", "url": "https://example.com"}],
        "share_target": {"action": "/admin"},
    }
    with TestClient(app) as client:
        for tag in ("coffee", "Tea%20%26%20cake"):
            page = f"/ext/demoext/42/{tag}"
            manifest = f"/ext-manifest/demoext/42/{tag}"
            wrapper = client.get(page, params={"shop": "other", "secret": "private"})
            assert f'rel="manifest" href="{manifest}"' in wrapper.text
            response = client.get(manifest)
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/manifest+json"
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["cache-control"] == "no-store"
            data = response.json()
            assert data["id"] == page
            assert data["start_url"] == data["scope"] == f"{page}/"
            assert data["shortcuts"] == [{"name": "Shop", "url": f"{page}/"}]
            assert data["display"] == "standalone"
            assert data["theme_color"] == "#123456"
            assert data["icons"][0]["src"] == icon
            assert data["icons"][0]["type"] == "image/png"
            assert "share_target" not in data
        assert invoke.await_args.args == (
            "demoext",
            "render",
            {"shop": "42", "tag": "Tea & cake"},
        )
        assert invoke.await_args.kwargs["owner_id"] == "owner"
        assert invoke.await_args.kwargs["user"] is None
        assert invoke.await_args.kwargs["access_token"] is None
        assert client.get(manifest, params={"shop": "other"}).status_code == 400
        assert invoke.await_count == 2
        about = client.get("/ext/demoext/about?web_manifest=/other")
        assert 'rel="manifest"' not in about.text
        assert (
            client.get("/api/v1/ext/demoext/manifest/42/coffee").json()
            == invoke.return_value
        )
        assert unregister_wasm_extension_api_routes(app, "demoext")
        assert client.get(manifest).status_code == 404


@pytest.mark.parametrize(
    "src",
    [
        "https://example.com/icon.png",
        "//example.com/icon.png",
        "/ext-assets/other/icon.png",
        "/ext-assets/demoext/../other/icon.png",
        "/ext-assets/demoext/%2e%2e/icon.png",
        "/ext-assets/demoext/a\\..\\icon.png",
        "/ext-assets/demoext/icon.svg",
        "/ext-assets/demoext/icon.png?secret=x",
    ],
)
def test_wasm_manifest_rejects_unsafe_icons(manifest_app, src):
    app, invoke = manifest_app
    invoke.return_value = {"name": "Shop", "icons": [{"src": src, "sizes": "512x512"}]}
    response = TestClient(app).get("/ext-manifest/demoext/42/coffee")
    assert response.status_code == 500
    assert src not in response.text


def test_wasm_ui_route_matching_and_bridge_public_api_filtering(tmp_path: Path):
    extension = _wasm_extension(tmp_path)

    matched = _match_wasm_extension_ui_route(extension, "/ext/demo/abc")
    public_routes = _wasm_extension_bridge_api_routes(extension, public=True)
    private_routes = _wasm_extension_bridge_api_routes(extension, public=False)

    assert matched["auth"] == "user"
    assert matched["route_params"] == {"item_id": "abc"}
    assert public_routes == [
        {
            "method": "GET",
            "path": "/api/v1/ext/demoext/public/{item_id}",
            "pattern": "^/api/v1/ext/demoext/public/[^/]+$",
        }
    ]
    assert {route["path"] for route in private_routes} == {
        "/api/v1/ext/demoext/public/{item_id}",
        "/api/v1/ext/demoext/private/{item_id}",
    }


@pytest.mark.parametrize("http_mode", [False, True])
def test_wasm_response_mode_is_opt_in_for_each_route(tmp_path, mocker, http_mode):
    route = {"method": "POST", "path": "/jobs", "export": "render", "auth": "public"}
    if http_mode:
        route["response_mode"] = "http"
    app = FastAPI()
    register_wasm_extension_api_routes(
        app, _wasm_extension(tmp_path, api_routes=[route])
    )
    result = {
        "status": 202,
        "headers": {"Content-Type": "application/example+json", "Retry-After": "30"},
        "body": ["queued"],
    }
    mocker.patch(
        "lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export",
        return_value=result,
    )
    mocker.patch(
        "lnbits.core.wasm_ext.routes.api.get_wasm_runtime_limits_for_extension",
        return_value={"wasm_runtime_max_request_bytes": 1024},
    )
    response = TestClient(app).post("/api/v1/ext/demoext/jobs", json={})
    assert "access-control-allow-origin" not in response.headers
    if http_mode:
        assert response.status_code == 202
        assert response.headers["content-type"] == "application/example+json"
        assert response.headers["retry-after"] == "30"
        assert response.json() == ["queued"]
    else:
        assert response.status_code == 200 and response.json() == result
        assert "retry-after" not in response.headers


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"status": "200"},
        {"status": 101},
        {"status": 600},
        {"status": 204, "body": {"ok": True}},
        {"status": 200, "headers": []},
        {"status": 200, "headers": {"Content-Type": "text/html"}},
        {"status": 200, "headers": {"Content-Type": "text/plain"}, "body": {}},
        {"status": 200, "headers": {"Set-Cookie": "example=1"}},
        {"status": 200, "headers": {"Content-Disposition": "attachment"}},
        {"status": 200, "headers": {"Content-Length": "10"}},
        {"status": 200, "headers": {"ETag": "invalid\nvalue"}},
        {"status": 200, "headers": {"ETag": "one", "etag": "two"}},
    ],
)
def test_wasm_http_response_rejects_invalid_guest_output(result):
    with pytest.raises(HTTPException) as error:
        wasm_http_response(result)
    assert error.value.status_code == 500


def test_wasm_http_response_supports_text_and_empty_responses():
    response = wasm_http_response(
        {
            "status": 200,
            "headers": {"Content-Type": "text/plain; charset=utf-8"},
            "body": "completed",
        }
    )
    assert response.body == b"completed"
    assert response.headers["x-content-type-options"] == "nosniff"
    empty = wasm_http_response({"status": 204})
    assert empty.status_code == 204 and empty.body == b""
    assert "content-length" not in empty.headers


def test_wasm_api_routes_are_included_in_openapi(tmp_path: Path):
    app = FastAPI()
    app.openapi_schema = {"stale": True}

    register_wasm_extension_api_routes(app, _wasm_extension(tmp_path))

    assert app.openapi_schema is None
    schema = app.openapi()
    assert "/api/v1/ext/demoext/public/{item_id}" in schema["paths"]
    assert "/api/v1/ext/demoext/private/{item_id}" in schema["paths"]
    assert schema["paths"]["/api/v1/ext/demoext/public/{item_id}"]["get"]["tags"] == [
        "Demo"
    ]
    assert schema["paths"]["/api/v1/ext/demoext/private/{item_id}"]["post"]["tags"] == [
        "Demo"
    ]


@pytest.mark.parametrize(
    "role,status",
    [
        ("anonymous", 401),
        ("enabled_only", 403),
        ("disabled", 403),
        ("other_extension", 403),
        ("unrestricted_extension", 403),
        ("granted", 200),
        ("admin", 200),
        ("admin_without_password", 403),
    ],
)
def test_admin_management_routes(role, status, tmp_path, mocker, settings):
    settings.lnbits_admin_users = ["admin", "admin_without_password"]
    if role != "unrestricted_extension":
        settings.lnbits_admin_extensions = ["demoext"]
    app = FastAPI()
    (tmp_path / "index.html").write_text("<html></html>")
    extension = _wasm_extension(
        tmp_path,
        api_routes=[
            {
                "method": "POST",
                "path": "/config",
                "export": "private_render",
                "auth": "admin",
            }
        ],
    )
    # Reload an existing user page with a stricter access policy.
    register_wasm_extension_ui_routes(app, extension)
    extension.config.ui_routes[0].auth = "admin"
    register_wasm_extension_api_routes(app, extension)
    register_wasm_extension_ui_routes(app, extension)
    account = Account(id=role, password_hash="hash" if role == "admin" else None)
    assignment = UserExtension(
        user=account.id,
        extension="otherext" if role == "other_extension" else "demoext",
        active=role != "disabled",
        admin_access_granted=role != "enabled_only",
    )
    assignments = {(assignment.user, assignment.extension): assignment}
    mocker.patch(
        "lnbits.decorators.get_user_extension",
        side_effect=lambda user_id, ext_id, conn=None: assignments.get(
            (user_id, ext_id)
        ),
    )

    async def current_account(*args):
        if role == "anonymous":
            raise HTTPException(401)
        return account

    async def account_dependency():
        return await current_account()

    app.dependency_overrides[check_account_exists] = account_dependency
    app.dependency_overrides[check_access_token] = lambda: None
    mocker.patch(
        "lnbits.core.wasm_ext.routes.ui.optional_user_id", return_value=account.id
    )
    mocker.patch(
        "lnbits.core.wasm_ext.routes.ui.get_user_from_account", return_value=None
    )
    mocker.patch(
        "lnbits.core.wasm_ext.routes.ui.check_account_exists",
        side_effect=current_account,
    )
    mocker.patch(
        "lnbits.core.wasm_ext.routes.ui._wasm_extension_granted_permission_ids",
        return_value=set(),
    )
    mocker.patch(
        "lnbits.core.wasm_ext.routes.api.get_wasm_runtime_limits_for_extension",
        return_value={"wasm_runtime_max_request_bytes": 1000},
    )
    invoke = mocker.patch(
        "lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export",
        return_value={"ok": True},
    )
    with TestClient(app) as client:
        assert client.post("/api/v1/ext/demoext/config").status_code == status
        assert client.get("/ext/demo/1").status_code == status
        frame_config = client.post(
            "/api/v1/ext/demoext/_ui/frame", json={"path": "/ext/demo/1"}
        )
        assert frame_config.status_code == status
        if status == 200:
            assert frame_config.json()["hideHeader"] is False
        frame_url = frame_config.json().get("frameUrl", "/ext-frame/demoext/0")
        assert client.get(frame_url).status_code == status
        if role == "granted":
            pending_frame = client.post(
                "/api/v1/ext/demoext/_ui/frame", json={"path": "/ext/demo/1"}
            ).json()["frameUrl"]
            assignment.admin_access_granted = False
            assert client.get(pending_frame).status_code == 403
            assert client.get("/ext/demo/1").status_code == 403
            assert (
                client.post(
                    "/api/v1/ext/demoext/_ui/frame", json={"path": "/ext/demo/1"}
                ).status_code
                == 403
            )
            assert client.post("/api/v1/ext/demoext/config").status_code == 403
    if status == 200:
        invoke.assert_awaited_once()
        assert invoke.await_args.kwargs["context"] == "admin"
        assert invoke.await_args.kwargs["owner_id"] == "extension:demoext"
        assert invoke.await_args.kwargs["user"] is None
        assert invoke.await_args.kwargs["access_token"] is None
    else:
        invoke.assert_not_awaited()


def test_wasm_api_routes_load_openapi_operation_fragment(tmp_path: Path):
    app = FastAPI()
    openapi_dir = tmp_path / "wasm"
    openapi_dir.mkdir()
    (openapi_dir / "openapi.json").write_text(
        json.dumps(
            {
                "schemas": {
                    "DemoItem": {
                        "type": "object",
                        "required": ["id", "name"],
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                        },
                    }
                },
                "routes": {
                    "list_demo_items": {
                        "summary": "List demo items",
                        "description": "Returns demo items.",
                        "operationId": "demoext_list_demo_items",
                        "tags": ["Ignored"],
                        "responses": {
                            "200": {
                                "description": "Demo item list",
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "items": {
                                                    "type": "array",
                                                    "items": {
                                                        "$ref": "#/schemas/DemoItem"
                                                    },
                                                }
                                            },
                                        }
                                    }
                                },
                            }
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    register_wasm_extension_api_routes(
        app,
        _wasm_extension(
            tmp_path,
            openapi="wasm/openapi.json",
            extra_exports=[{"name": "list-demo-items", "visibility": "public"}],
            api_routes=[
                {
                    "method": "GET",
                    "path": "/public/{item_id}",
                    "export": "list-demo-items",
                    "auth": "public",
                }
            ],
        ),
    )

    operation = app.openapi()["paths"]["/api/v1/ext/demoext/public/{item_id}"]["get"]
    item_schema = operation["responses"]["200"]["content"]["application/json"][
        "schema"
    ]["properties"]["items"]["items"]
    assert operation["summary"] == "List demo items"
    assert operation["description"] == "Returns demo items."
    assert operation["operationId"] == "demoext_list_demo_items"
    assert operation["tags"] == ["Demo"]
    assert item_schema["properties"]["name"] == {"type": "string"}


def test_wasm_api_routes_allow_route_openapi_fragment_override(tmp_path: Path):
    app = FastAPI()
    openapi_dir = tmp_path / "wasm"
    openapi_dir.mkdir()
    (openapi_dir / "openapi.json").write_text(
        json.dumps(
            {
                "routes": {
                    "render": {
                        "summary": "Default render docs",
                        "operationId": "demoext_render",
                    },
                    "custom-render": {
                        "summary": "Custom render docs",
                        "operationId": "demoext_custom_render",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    register_wasm_extension_api_routes(
        app,
        _wasm_extension(
            tmp_path,
            openapi="wasm/openapi.json",
            api_routes=[
                {
                    "method": "GET",
                    "path": "/public/{item_id}",
                    "export": "render",
                    "auth": "public",
                    "openapi": "#/routes/custom-render",
                }
            ],
        ),
    )

    operation = app.openapi()["paths"]["/api/v1/ext/demoext/public/{item_id}"]["get"]
    assert operation["summary"] == "Custom render docs"
    assert operation["operationId"] == "demoext_custom_render"


def test_wasm_api_routes_add_success_response_example_for_redoc(tmp_path: Path):
    app = FastAPI()
    openapi_dir = tmp_path / "wasm"
    openapi_dir.mkdir()
    (openapi_dir / "openapi.json").write_text(
        json.dumps(
            {
                "schemas": {
                    "DemoItem": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "count": {"type": "integer"},
                        },
                    },
                    "DemoResponse": {
                        "type": "object",
                        "required": ["ok", "data"],
                        "properties": {
                            "ok": {"type": "boolean", "enum": [True]},
                            "data": {
                                "type": "object",
                                "properties": {
                                    "items": {
                                        "type": "array",
                                        "items": {"$ref": "#/schemas/DemoItem"},
                                    }
                                },
                            },
                        },
                    },
                    "ErrorResponse": {
                        "type": "object",
                        "required": ["ok", "error"],
                        "properties": {
                            "ok": {"type": "boolean", "enum": [False]},
                            "error": {"type": "string"},
                        },
                    },
                },
                "routes": {
                    "render": {
                        "summary": "Render",
                        "responses": {
                            "200": {
                                "description": "Success or extension-level error.",
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "oneOf": [
                                                {"$ref": "#/schemas/DemoResponse"},
                                                {"$ref": "#/schemas/ErrorResponse"},
                                            ]
                                        }
                                    }
                                },
                            }
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    register_wasm_extension_api_routes(
        app,
        _wasm_extension(
            tmp_path,
            openapi="wasm/openapi.json",
            api_routes=[
                {
                    "method": "GET",
                    "path": "/public/{item_id}",
                    "export": "render",
                    "auth": "public",
                }
            ],
        ),
    )

    json_content = app.openapi()["paths"]["/api/v1/ext/demoext/public/{item_id}"][
        "get"
    ]["responses"]["200"]["content"]["application/json"]
    assert json_content["example"] == {
        "ok": True,
        "data": {"items": [{"id": "string", "count": 0}]},
    }


def test_wasm_api_routes_ignore_missing_openapi_fragment(tmp_path: Path):
    app = FastAPI()

    register_wasm_extension_api_routes(
        app,
        _wasm_extension(
            tmp_path,
            api_routes=[
                {
                    "method": "GET",
                    "path": "/public/{item_id}",
                    "export": "render",
                    "auth": "public",
                    "openapi": "wasm/missing.json#/routes/list_demo_items",
                }
            ],
        ),
    )

    operation = app.openapi()["paths"]["/api/v1/ext/demoext/public/{item_id}"]["get"]
    assert operation["summary"] == "GET /public/{item_id}"
    assert operation["operationId"] == "demoext_get_public_item_id"


def test_wasm_api_routes_replace_same_extension_routes_on_upgrade(tmp_path: Path):
    app = FastAPI()
    route_path = "/api/v1/ext/demoext/public/{item_id}"

    async def legacy_handler() -> dict[str, bool]:
        return {"legacy": True}

    app.add_api_route(
        route_path,
        legacy_handler,
        methods=["GET"],
        name=f"demoext:GET:{route_path}",
        include_in_schema=False,
    )
    app.openapi_schema = {"stale": True}

    register_wasm_extension_api_routes(app, _wasm_extension(tmp_path))

    routes = _matching_routes(app, route_path, "GET")
    assert len(routes) == 1
    assert routes[0].endpoint != legacy_handler
    assert routes[0].include_in_schema is True
    assert app.openapi_schema is None
    assert route_path in app.openapi()["paths"]


def test_wasm_api_routes_remove_obsolete_routes_on_upgrade(tmp_path: Path):
    app = FastAPI()
    route_path = "/api/v1/ext/demoext/removed"

    async def removed_handler() -> dict[str, bool]:
        return {"removed": True}

    app.add_api_route(
        route_path,
        removed_handler,
        methods=["GET"],
        name=f"demoext:GET:{route_path}",
    )
    app.openapi_schema = {"stale": True}

    register_wasm_extension_api_routes(app, _wasm_extension(tmp_path))

    assert _matching_routes(app, route_path, "GET") == []
    assert app.openapi_schema is None
    assert route_path not in app.openapi()["paths"]


def test_wasm_api_route_cleanup_preserves_ui_frame_config_route(tmp_path: Path):
    app = FastAPI()
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    extension = _wasm_extension(tmp_path)
    frame_config_path = "/api/v1/ext/demoext/_ui/frame"
    api_route_path = "/api/v1/ext/demoext/public/{item_id}"

    register_wasm_extension_ui_routes(app, extension)
    assert _matching_routes(app, frame_config_path, "POST") != []

    register_wasm_extension_api_routes(app, extension)

    assert _matching_routes(app, frame_config_path, "POST") != []
    assert _matching_routes(app, api_route_path, "GET") != []

    assert unregister_wasm_extension_api_routes(app, "demoext") is True
    assert _matching_routes(app, api_route_path, "GET") == []
    assert _matching_routes(app, frame_config_path, "POST") != []


def test_wasm_api_routes_are_removed_from_openapi_on_uninstall(tmp_path: Path):
    app = FastAPI()
    route_path = "/api/v1/ext/demoext/public/{item_id}"

    register_wasm_extension_api_routes(app, _wasm_extension(tmp_path))
    assert route_path in app.openapi()["paths"]

    assert unregister_wasm_extension_api_routes(app, "demoext") is True

    assert app.openapi_schema is None
    assert _matching_routes(app, route_path, "GET") == []
    assert route_path not in app.openapi()["paths"]


@pytest.mark.anyio
async def test_wasm_api_route_owner_context_uses_configured_storage_row(
    tmp_path: Path, mocker
):
    extension = _wasm_extension(tmp_path)
    route_config = parse_wasm_extension_config(
        "demoext",
        {
            "id": "demoext",
            "name": "Demo",
            "short_description": "Demo extension",
            "version": "1.0.0",
            "extension_type": "wasm",
            "wasm": {
                "module": "extension.wasm",
                "exports": [{"name": "finish", "visibility": "public"}],
            },
            "api_routes": [
                {
                    "method": "POST",
                    "path": "/games/{game_id}/finish",
                    "export": "finish",
                    "auth": "public",
                    "path_params": {"game_id": "gameId"},
                    "ownerContext": {"table": "games", "idParam": "gameId"},
                }
            ],
        },
    ).api_routes[0]
    owner_lookup = mocker.patch(
        "lnbits.core.wasm_ext.routes.api.storage_get_row_owner_id",
        mocker.AsyncMock(return_value="owner-1"),
    )

    context, owner_id = await _wasm_route_context(
        extension,
        route_config,
        WasmRoutePayload({"gameId": "game-1"}, request_bytes=10),
    )

    assert (context, owner_id) == ("event", "owner-1")
    owner_lookup.assert_awaited_once_with("demoext", "games", "game-1")


def test_wasm_static_core_assets_and_html_like_text_assets_are_guarded(tmp_path: Path):
    preview = _wasm_extension_core_asset_response("_lnbits/camera-preview.js")
    assert preview.headers["Content-Type"].startswith("text/javascript")
    assert preview.headers["X-Content-Type-Options"] == "nosniff"
    response = _wasm_extension_core_asset_response("_lnbits/material-icons.css")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "no-store"
    assert WASM_EXTENSION_STATIC_MIME_TYPES[".ogg"] == "audio/ogg"

    for path in ["_lnbits/../bundle.min.css", "_lnbits/missing.css"]:
        with pytest.raises(HTTPException) as exc_info:
            _wasm_extension_core_asset_response(path)
        assert exc_info.value.status_code == 404

    script_path = tmp_path / "app.js"
    script_path.write_text("<script>alert(1)</script>", encoding="utf-8")
    with pytest.raises(HTTPException) as html_like:
        _reject_html_like_wasm_static_asset(script_path)
    assert html_like.value.status_code == 404


class _FakeRequest:
    method = "POST"

    def __init__(
        self,
        chunks: list[bytes],
        *,
        content_length: str | None = None,
        path_params: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
    ) -> None:
        self._chunks = chunks
        self.headers: dict[str, str] = {}
        if content_length is not None:
            self.headers["content-length"] = content_length
        self.path_params = path_params or {}
        self.query_params = query_params or {}
        self.stream_started = False

    async def stream(self) -> AsyncIterator[bytes]:
        self.stream_started = True
        for chunk in self._chunks:
            yield chunk


def _wasm_extension(
    root_path: Path,
    *,
    ui_routes: list[dict] | None = None,
    api_routes: list[dict] | None = None,
    openapi: str | None = None,
    extra_exports: list[dict] | None = None,
) -> WasmExtension:
    extension_config = {
        "id": "demoext",
        "name": "Demo",
        "short_description": "Demo extension",
        "version": "1.0.0",
        "extension_type": "wasm",
        "wasm": {
            "module": "extension.wasm",
            "exports": [
                {"name": "render", "visibility": "public"},
                {"name": "private_render", "visibility": "authenticated"},
                {"name": "on_invoice_paid", "visibility": "event"},
                *(extra_exports or []),
            ],
        },
        "ui_routes": ui_routes
        or [
            {
                "path": "/demo/{item_id}",
                "entrypoint": "index.html",
                "auth": "user",
            }
        ],
        "api_routes": api_routes
        or [
            {
                "method": "GET",
                "path": "/public/{item_id}",
                "export": "render",
                "auth": "public",
            },
            {
                "method": "POST",
                "path": "/private/{item_id}",
                "export": "private_render",
                "auth": "user",
            },
        ],
    }
    if openapi:
        extension_config["openapi"] = openapi
    config = parse_wasm_extension_config("demoext", extension_config)
    return WasmExtension(
        id="demoext",
        name="Demo",
        version="1.0.0",
        root_path=root_path,
        module_path=root_path / "extension.wasm",
        wit_path=None,
        world="",
        exports=config.wasm.exports,
        config=config,
    )


def _request_with_query(token: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "server": ("testserver", 80),
            "path": "/ext-frame/demoext/0",
            "query_string": f"frame_token={token}".encode(),
            "headers": [],
        }
    )


def _matching_routes(app: FastAPI, route_path: str, method: str) -> list:
    return [
        route
        for route in app.router.routes
        if getattr(route, "path", None) == route_path
        and method in (getattr(route, "methods", set()) or set())
    ]
