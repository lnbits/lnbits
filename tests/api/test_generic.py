import ipaddress
import json
from unittest.mock import AsyncMock

import pytest
from bech32 import bech32_encode
from lnurl import url_encode
from markupsafe import escape
from pytest_mock.plugin import MockerFixture

from lnbits.core.models.users import User
from lnbits.settings import Settings


def rendered_settings(html: str) -> dict:
    data = html.split("const SETTINGS = ", 1)[1]
    return json.JSONDecoder().raw_decode(data)[0]


@pytest.mark.anyio
async def test_ui_settings_by_role(
    http_client,
    settings: Settings,
    user_headers_from,
    admin_user: User,
    superuser_token: str,
    monkeypatch,
):
    monkeypatch.setattr(settings, "lnbits_service_fee_wallet", "private-fee-wallet")
    monkeypatch.setattr(settings, "lnbits_installed_extensions_ids", {"admin-only-ext"})
    monkeypatch.setattr(settings, "has_nodemanager", True)
    monkeypatch.setattr(settings, "has_holdinvoice", True)
    user_fields = {"hasHoldinvoice", "version", "nostrConfigured", "telegramConfigured"}
    admin_fields = {
        "extensions",
        "hasNodemanager",
        "showNodemanager",
        "showAdmin",
        "showAudit",
    }

    async def read_page(path, headers=None):
        response = await http_client.get(path, headers=headers)
        assert response.status_code == 200
        data = rendered_settings(response.text)
        assert "private-fee-wallet" not in response.text
        assert {
            "serviceFeeWallet",
            "emailConfigured",
            "hasFirstInstallToken",
        }.isdisjoint(data)
        assert data["denomination"] == settings.lnbits_denomination
        if path == "/wallet":
            assert "no-store" in response.headers["cache-control"]
        return data

    public = await read_page("/")
    assert (user_fields | admin_fields).isdisjoint(public)
    user = await read_page("/wallet", user_headers_from)
    assert user_fields <= user.keys()
    assert admin_fields.isdisjoint(user)
    assert user["hasHoldinvoice"] is True

    login = await http_client.post(
        "/api/v1/auth", json={"username": admin_user.username, "password": "secret1234"}
    )
    for token in (login.json()["access_token"], superuser_token):
        admin = await read_page("/wallet", {"Authorization": f"Bearer {token}"})
        assert (user_fields | admin_fields) <= admin.keys()
        assert admin["hasNodemanager"] is True
        assert admin["extensions"] == ["admin-only-ext"]
    # A public route must stay public even with an admin session.
    assert await read_page("/") == public
    assert await read_page("/node/public") == public


@pytest.mark.anyio
@pytest.mark.parametrize("token", [None, "setup-token-for-test"])
async def test_first_install_settings(
    http_client, settings: Settings, monkeypatch, token
):
    monkeypatch.setattr(settings, "first_install", True)
    monkeypatch.setattr(settings, "first_install_token", token)
    response = await http_client.get("/first_install")
    assert response.status_code == 200
    assert rendered_settings(response.text)["hasFirstInstallToken"] is (
        token is not None
    )
    assert "setup-token-for-test" not in response.text
    assert "no-store" in response.headers["cache-control"]
    monkeypatch.setattr(settings, "first_install", False)
    assert "hasFirstInstallToken" not in rendered_settings(
        (await http_client.get("/")).text
    )


@pytest.mark.anyio
async def test_public_cache_key_and_health(http_client, settings: Settings):
    page = await http_client.get("/")
    key = rendered_settings(page.text)["cacheKey"]
    assert key and key != str(settings.server_startup_time)
    assert f"?v={key}" in page.text
    worker = await http_client.get("/service-worker.js")
    assert f"lnbits-{key}-" in worker.text
    assert str(settings.server_startup_time) not in worker.text
    health = await http_client.get("/api/v1/health")
    assert set(health.json()) == {"server_time"}


@pytest.mark.anyio
async def test_core_views_generic(client):
    response = await client.get("/")
    assert response.status_code == 200, f"{response.url} {response.status_code}"


@pytest.mark.anyio
async def test_missing_page_and_missing_wallet_use_their_own_layouts(
    http_client, superuser_token: str
):
    http_client.cookies.set("cookie_access_token", superuser_token)
    headers = {"Accept": "text/html"}

    missing_page = await http_client.get("/nopage", headers=headers)
    assert missing_page.status_code == 404
    assert '<lnbits-error code="404" message="Page not found.">' in missing_page.text
    assert '<template id="page-wallet">' not in missing_page.text
    assert "<lnbits-qrcode-scanner" not in missing_page.text
    assert '<template id="lnbits-qrcode-scanner">' not in missing_page.text

    missing_wallet = await http_client.get("/wallet/no-wallet", headers=headers)
    assert missing_wallet.status_code == 200
    assert "window.g.isPublicPage = false" in missing_wallet.text
    assert "<lnbits-drawer" in missing_wallet.text
    assert '<template id="page-wallet">' in missing_wallet.text
    assert "<lnbits-qrcode-scanner" in missing_wallet.text
    assert '<template id="lnbits-qrcode-scanner">' in missing_wallet.text


@pytest.mark.anyio
async def test_blockexplorer_refresh_preserves_authenticated_shell(
    http_client, settings: Settings, superuser_token: str
):
    settings.lnbits_blockexplorer_enabled = True
    settings.lnbits_blockexplorer_public_api = True
    http_client.cookies.set("cookie_access_token", superuser_token)

    response = await http_client.get("/blockexplorer")

    assert response.status_code == 200
    assert "window.g.isPublicPage = false" in response.text
    assert "window.g.user =" in response.text


@pytest.mark.anyio
async def test_public_blockexplorer_has_separate_route(http_client, settings: Settings):
    settings.lnbits_blockexplorer_enabled = True
    settings.lnbits_blockexplorer_public_api = True

    backend_response = await http_client.get("/blockexplorer")
    public_response = await http_client.get("/blockexplorer/public")

    assert backend_response.status_code == 401
    assert public_response.status_code == 200
    assert "window.g.isPublicPage = false" not in public_response.text


@pytest.mark.anyio
async def test_lnurlwallet_rejects_private_callback(
    http_client, settings: Settings, mocker: MockerFixture
):
    async def resolve(host: str, _port: int | None):
        address = "169.254.169.254" if host == "metadata.example" else "93.184.216.34"
        return [ipaddress.ip_address(address)]

    mocker.patch(
        "lnbits.core.services.lnurl._resolve_lnurl_host",
        AsyncMock(side_effect=resolve),
    )
    send = mocker.patch(
        "lnbits.core.services.lnurl._send_lnurl_request",
        AsyncMock(
            return_value=(
                200,
                {},
                json.dumps(
                    {
                        "tag": "withdrawRequest",
                        "callback": "https://metadata.example/callback",
                        "k1": "test-k1",
                        "minWithdrawable": 1000,
                        "maxWithdrawable": 1000,
                    }
                ).encode(),
            )
        ),
    )

    response = await http_client.get(
        "/lnurlwallet",
        params={"lightning": url_encode("https://safe.example/lnurl")},
    )

    assert response.status_code == 400
    assert response.json() == {
        "detail": (
            "LNURL request target resolves to a private or non-global IP address."
        )
    }
    send.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    ['"><script>alert(1)</script>', '"><img/src=x/onerror=alert(1)>'],
)
@pytest.mark.parametrize(
    "headers",
    [
        {"Accept": "text/html"},
        {"User-Agent": "Mozilla/5.0"},
        {"Accept": "application/json"},
    ],
)
async def test_lnurlwallet_rejects_html_in_prefix(
    http_client, mocker: MockerFixture, payload: str, headers: dict
):
    handle = mocker.patch("lnbits.core.views.generic.handle", new_callable=AsyncMock)
    create_user = mocker.patch(
        "lnbits.core.views.generic.create_user_account", new_callable=AsyncMock
    )

    response = await http_client.get(
        "/lnurlwallet",
        params={"lightning": bech32_encode(payload, [])},
        headers=headers,
    )

    assert response.status_code == 400
    if headers.get("Accept") == "application/json":
        assert response.json() == {
            "detail": f"Invalid data or Human Readable Prefix (HRP): {payload}."
        }
    else:
        assert response.headers["content-type"].startswith("text/html")
        assert payload not in response.text
        assert f'message="{escape(payload + ".")}"' in response.text
    handle.assert_not_awaited()
    create_user.assert_not_awaited()


# check GET /wallet: wrong user, expect 400
@pytest.mark.anyio
async def test_get_wallet_with_nonexistent_user(client):
    response = await client.get("wallet", params={"usr": "1"})
    assert response.status_code == 400, f"{response.url} {response.status_code}"


# check GET /wallet: wallet and user
@pytest.mark.anyio
async def test_get_wallet_with_user_and_wallet(client, to_user, to_wallet):
    response = await client.get(
        "wallet", params={"usr": to_user.id, "wal": to_wallet.id}
    )
    assert response.status_code == 200, f"{response.url} {response.status_code}"


# check GET /extensions: extensions list
@pytest.mark.anyio
async def test_get_extensions(client, to_user):
    response = await client.get("extensions", params={"usr": to_user.id})
    assert response.status_code == 200, f"{response.url} {response.status_code}"


# check GET /extensions: extensions list wrong user, expect 400
@pytest.mark.anyio
async def test_get_extensions_wrong_user(client):
    response = await client.get("extensions", params={"usr": "1"})
    assert response.status_code == 400, f"{response.url} {response.status_code}"


# check GET /extensions: no user given, expect code 400 bad request
@pytest.mark.anyio
async def test_get_extensions_no_user(client):
    response = await client.get("extensions")
    # bad request
    assert response.status_code == 401, f"{response.url} {response.status_code}"


ADMIN_PATHS = [
    "/users",
    "/audit",
    "/scheduler",
    "/node",
    "/admin",
]


# Test admin access to protected paths
@pytest.mark.anyio
@pytest.mark.parametrize("path", ADMIN_PATHS)
async def test_admin_paths_access_granted_for_admin(
    client, admin_user: User, path: str
):
    response = await client.post(
        "/api/v1/auth", json={"username": admin_user.username, "password": "secret1234"}
    )

    assert response.status_code == 200, "Admin logs in OK"
    access_token = response.json().get("access_token")
    assert access_token is not None

    response = await client.get(
        path, headers={"Authorization": f"Bearer {access_token}"}
    )
    assert (
        response.status_code == 200
    ), f"{path} should be accessible for admin, got {response.status_code}"


# Test non-admin access to protected paths
@pytest.mark.anyio
@pytest.mark.parametrize("path", ADMIN_PATHS)
async def test_admin_paths_access_denied_for_non_admin(
    client, to_user: User, path: str
):
    client.cookies.clear()
    response = await client.get(path, params={"usr": to_user.id})
    assert response.status_code in (
        401,
        403,
    ), f"{path} should be forbidden for non-admin, got {response.status_code}"


@pytest.mark.anyio
async def test_scheduler_requires_authentication(http_client):
    response = await http_client.get("/scheduler")
    assert response.status_code == 401


@pytest.mark.anyio
@pytest.mark.parametrize("admin_ui_enabled, status_code", [(True, 200), (False, 503)])
async def test_scheduler_superuser_access(
    http_client,
    settings: Settings,
    superuser_token: str,
    admin_ui_enabled: bool,
    status_code: int,
):
    settings.lnbits_admin_ui = admin_ui_enabled
    response = await http_client.get(
        "/scheduler", headers={"Authorization": f"Bearer {superuser_token}"}
    )
    assert response.status_code == status_code
