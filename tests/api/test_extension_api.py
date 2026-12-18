import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import nostr_sdk as sdk
import pytest
from fastapi import HTTPException
from starlette.requests import Request
from wasmtime import wat2wasm

from lnbits.core.crud.db_versions import get_db_version, update_migration_version
from lnbits.core.crud.extensions import (
    create_installed_extension,
    delete_installed_extension,
    get_installed_extension,
    get_user_extension,
    update_user_extension,
)
from lnbits.core.crud.settings import get_settings_field, set_settings_field
from lnbits.core.crud.users import get_account, update_account
from lnbits.core.crud.wallets import create_wallet
from lnbits.core.db import db
from lnbits.core.models import Account, CreateInvoice
from lnbits.core.models.extensions import (
    CreateExtension,
    CreateExtensionReview,
    ExplicitRelease,
    Extension,
    ExtensionArchiveValidationError,
    ExtensionConfig,
    ExtensionManifestType,
    ExtensionPermission,
    ExtensionPermissionsUpdate,
    ExtensionRelease,
    InstallableExtension,
    Manifest,
    PayToEnableInfo,
    ReleasePaymentInfo,
    UserExtensionInfo,
    WasmRuntimeLimitsUpdate,
    wasm_extension_icon_url,
)
from lnbits.core.models.users import AccountId
from lnbits.core.services import lnurl
from lnbits.core.services.extensions import uninstall_extension
from lnbits.core.services.payments import create_wallet_invoice
from lnbits.core.services.users import create_user_account
from lnbits.core.views.extension_api import (
    api_activate_extension,
    api_deactivate_extension,
    api_disable_extension,
    api_enable_extension,
    api_extension_details,
    api_get_user_extensions,
    api_get_wasm_runtime_limit_extensions,
    api_install_extension,
    api_uninstall_extension,
    api_update_extension_permissions,
    api_update_pay_to_enable,
    api_update_wasm_runtime_limits,
    create_extension_review,
    delete_extension_db,
    extensions,
    get_extension_release,
    get_extension_releases,
    get_extension_reviews,
    get_extension_reviews_tags,
    get_pay_to_enable_invoice,
    get_pay_to_install_invoice,
)
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.wasm.invoke import _check_admin_extension_owner
from lnbits.decorators import check_user_extension_access
from lnbits.helpers import sha256s
from lnbits.settings import Settings
from lnbits.utils.safe_http import SafeHttpClient
from tests.helpers import (
    make_extension_release,
    make_installable_extension,
    make_lnurl_pay_response,
)


@pytest.mark.anyio
@pytest.mark.parametrize("ext_id", ["../data", "/outside-extension-root", "a\\b"])
async def test_extension_install_rejects_unsafe_ids_before_lookup(
    http_client, superuser_token, mocker, ext_id
):
    lookup = mocker.patch.object(InstallableExtension, "get_extension_release")
    cleanup = mocker.patch.object(InstallableExtension, "clean_extension_files")
    wasm_cleanup = mocker.patch.object(
        InstallableExtension, "clean_wasm_extension_files"
    )

    response = await http_client.post(
        "/api/v1/extension",
        headers={"Authorization": f"Bearer {superuser_token}"},
        json={
            "ext_id": ext_id,
            "source_repo": "https://example.com/manifest.json",
            "archive": "https://example.com/ext.zip",
            "version": "1.0.0",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"][0]["loc"] == ["body", "ext_id"]
    lookup.assert_not_called()
    cleanup.assert_not_called()
    wasm_cleanup.assert_not_called()


class _MockHTTPResponse:
    def __init__(
        self,
        *,
        json_data=None,
        text: str = "",
        status_code: int = 200,
        is_error: bool = False,
    ):
        self._json_data = json_data
        self.text = text
        self.status_code = status_code
        self.is_error = is_error

    def json(self):
        return self._json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise ValueError(self.text or "request failed")


class _MockHTTPClient:
    def __init__(self, responses: dict[str, _MockHTTPResponse]):
        self.responses = responses

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def get(self, url: str):
        return self.responses[url]

    async def post(self, url: str, json=None):
        return self.responses[url]


@pytest.mark.anyio
async def test_extension_api_install_details_and_release_endpoints(mocker):
    ext_id = f"ext_{uuid4().hex[:8]}"
    release = make_extension_release(ext_id)
    create_data = CreateExtension(
        ext_id=ext_id,
        archive=release.archive,
        source_repo=release.source_repo,
        version=release.version,
    )

    mocker.patch.object(
        InstallableExtension,
        "get_extension_release",
        mocker.AsyncMock(return_value=release),
    )
    mocker.patch(
        "lnbits.core.views.extension_api.install_extension",
        mocker.AsyncMock(return_value=Extension(code=ext_id, is_valid=True)),
    )
    activate_mock = mocker.patch(
        "lnbits.core.views.extension_api.activate_extension", mocker.AsyncMock()
    )

    installed = await api_install_extension(create_data)
    assert installed.code == ext_id
    assert "ln_address_warning" not in installed.model_dump()
    assert "ln_address_warning" not in Extension.model_fields
    activate_mock.assert_awaited_once()

    mocker.patch.object(
        InstallableExtension,
        "get_extension_releases",
        mocker.AsyncMock(return_value=[release]),
    )
    mocker.patch.object(
        ExtensionRelease,
        "fetch_release_details",
        mocker.AsyncMock(return_value={"description": "Extension details"}),
    )
    details = await api_extension_details(ext_id, release.details_link or "")
    assert details["description"] == "Extension details"
    assert details["icon"] == release.icon
    assert details["repo"] == release.repo

    installed_ext = make_installable_extension(
        ext_id,
        payments=[
            ReleasePaymentInfo(
                amount=55,
                pay_link=release.pay_link,
                payment_hash=f"payment_{uuid4().hex[:8]}",
            )
        ],
    )
    await create_installed_extension(installed_ext)
    releases = await get_extension_releases(ext_id)
    assert releases[0].paid_sats == 55
    assert not releases[0].can_select_ln_address

    config = ExtensionConfig(
        name=ext_id,
        short_description="Config",
        min_lnbits_version="0.1.0",
        max_lnbits_version=None,
    )
    mocker.patch.object(
        ExtensionConfig,
        "fetch_github_release_config",
        mocker.AsyncMock(return_value=config),
    )
    release_info = await get_extension_release("org", ext_id, "v1.0.0")
    assert release_info["is_version_compatible"] is True
    assert "lightning_address_handler" not in release_info
    assert "can_select_ln_address" not in release_info


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["network", "oversized"])
async def test_extension_api_download_failure_preserves_installed_wasm(
    tmp_path, settings, mocker, monkeypatch, failure
):
    monkeypatch.setattr(settings, "lnbits_data_folder", str(tmp_path))
    monkeypatch.setattr(settings, "lnbits_wasm_extensions_path", str(tmp_path / "wasm"))
    settings.lnbits_max_extension_archive_size_mb = 1
    installed = make_installable_extension("download_failure")
    installed.wasm_ext_dir.mkdir(parents=True)
    wasm_file = installed.wasm_ext_dir / "extension.wasm"
    wasm_file.write_bytes(b"installed wasm")
    with zipfile.ZipFile(installed.zip_path, "w") as archive:
        archive.writestr(
            "download_failure/config.json", json.dumps({"extension_type": "wasm"})
        )
    cached_archive = installed.zip_path.read_bytes()
    release = make_extension_release(installed.id, version="2.0.0")
    mocker.patch.object(
        InstallableExtension,
        "get_extension_release",
        mocker.AsyncMock(return_value=release),
    )
    mocker.patch(
        "lnbits.core.services.extensions.get_installed_extension",
        mocker.AsyncMock(return_value=installed),
    )
    mocker.patch(
        "lnbits.core.services.extensions.check_extensions_limit", mocker.AsyncMock()
    )
    stream = mocker.patch.object(SafeHttpClient, "stream").return_value
    if failure == "network":
        expected_error = "Offline"
        stream.__aenter__.side_effect = httpx.ConnectError(expected_error)
    else:
        expected_error = "Extension archive exceeds 1 MB"
        stream.__aenter__.return_value = httpx.Response(
            200, stream=httpx.ByteStream(b"x" * (1024 * 1024 + 1))
        )

    with pytest.raises(HTTPException) as exc:
        await api_install_extension(
            CreateExtension(
                ext_id=installed.id,
                archive=release.archive,
                source_repo=release.source_repo,
                version=release.version,
            )
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Cannot fetch extension archive file"
    assert exc.value.__cause__ is not None
    assert str(exc.value.__cause__.__cause__) == expected_error
    assert wasm_file.read_bytes() == b"installed wasm"
    assert installed.zip_path.read_bytes() == cached_archive


@pytest.mark.anyio
async def test_extension_api_archive_validation_failure_only_removes_zip(
    tmp_path,
    settings,
    mocker,
):
    ext_id = f"ext_{uuid4().hex[:8]}"
    release = make_extension_release(ext_id)
    create_data = CreateExtension(
        ext_id=ext_id,
        archive=release.archive,
        source_repo=release.source_repo,
        version=release.version,
    )
    original_data_folder = settings.lnbits_data_folder
    clean_python_mock = mocker.patch.object(
        InstallableExtension, "clean_extension_files"
    )
    clean_wasm_mock = mocker.patch.object(
        InstallableExtension, "clean_wasm_extension_files"
    )
    mocker.patch.object(
        InstallableExtension,
        "get_extension_release",
        mocker.AsyncMock(return_value=release),
    )
    mocker.patch(
        "lnbits.core.views.extension_api.install_extension",
        mocker.AsyncMock(
            side_effect=ExtensionArchiveValidationError("Invalid extension archive.")
        ),
    )

    try:
        settings.lnbits_data_folder = str(tmp_path / "data")
        zip_path = Path(settings.lnbits_data_folder, "zips", f"{ext_id}.zip")
        zip_path.parent.mkdir(parents=True)
        zip_path.write_bytes(b"archive")

        with pytest.raises(HTTPException) as exc:
            await api_install_extension(create_data)
    finally:
        settings.lnbits_data_folder = original_data_folder

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid extension archive."
    assert not zip_path.exists()
    clean_python_mock.assert_not_called()
    clean_wasm_mock.assert_not_called()


@pytest.mark.anyio
async def test_explicit_wasm_release_loads_install_permissions(
    settings,
    mocker,
):
    ext_id = f"wasm_{uuid4().hex[:8]}"
    non_wasm_ext_id = f"python_{uuid4().hex[:8]}"
    manifest_url = "https://extensions.example/manifest.json"
    details_link = f"https://extensions.example/{ext_id}/config.json"
    explicit_release = ExplicitRelease(
        id=ext_id,
        name="Explicit WASM Extension",
        version="1.0.0",
        archive=f"https://extensions.example/{ext_id}.zip",
        hash="archive-hash",
        repo=f"https://github.com/example/{ext_id}",
        icon=None,
        short_description="Explicit WASM release",
        min_lnbits_version="0.1.0",
        max_lnbits_version=None,
        html_url=None,
        warning=None,
        info_notification=None,
        critical_notification=None,
        details_link=details_link,
        paid_features=None,
        pay_link=None,
        extension_type="wasm",
    )
    non_wasm_release = explicit_release.model_copy(
        update={
            "id": non_wasm_ext_id,
            "name": "Explicit Python Extension",
            "details_link": f"https://extensions.example/{non_wasm_ext_id}/config.json",
            "extension_type": None,
        }
    )
    config_permissions = [ExtensionPermission(id="wallet.list")]
    config = ExtensionConfig(
        name=ext_id,
        short_description="Explicit WASM release",
        min_lnbits_version="0.1.0",
        max_lnbits_version=None,
        extension_type="wasm",
        permissions=config_permissions,
        api_routes=[{"lightning_address_handler": True}],
    )

    async def fetch_manifest(url):
        if url == manifest_url:
            return Manifest(extensions=[explicit_release, non_wasm_release])
        return Manifest()

    mocker.patch.object(settings, "lnbits_extensions_manifests", [])
    mocker.patch.object(settings, "lnbits_wasm_extensions_manifests", [manifest_url])
    mocker.patch.object(
        InstallableExtension,
        "fetch_manifest",
        mocker.AsyncMock(side_effect=fetch_manifest),
    )
    fetch_config_mock = mocker.patch.object(
        ExtensionConfig,
        "fetch_release_config",
        mocker.AsyncMock(return_value=config),
    )

    releases = await InstallableExtension.get_extension_releases(ext_id)

    assert len(releases) == 1
    assert releases[0].extension_type == "wasm"
    assert releases[0].manifest_type == ExtensionManifestType.WASM
    assert releases[0].permissions == config_permissions
    assert "lightning_address_handler" not in releases[0].model_dump()
    assert "can_select_ln_address" not in releases[0].model_dump()
    fetch_config_mock.assert_awaited_once_with(details_link)

    fetch_config_mock.reset_mock()
    non_wasm_releases = await InstallableExtension.get_extension_releases(
        non_wasm_ext_id
    )
    assert len(non_wasm_releases) == 1
    assert non_wasm_releases[0].extension_type is None
    assert non_wasm_releases[0].manifest_type == ExtensionManifestType.WASM
    assert non_wasm_releases[0].permissions == []
    fetch_config_mock.assert_not_awaited()

    without_handler = releases[0].model_copy(
        update={"lightning_address_handler": False}
    )
    mocker.patch.object(
        InstallableExtension,
        "get_extension_releases",
        mocker.AsyncMock(return_value=[*releases, without_handler]),
    )
    installed = mocker.patch(
        "lnbits.core.views.extension_api.get_installed_extension",
        mocker.AsyncMock(return_value=None),
    )
    api_releases = await get_extension_releases(ext_id)
    assert api_releases[0].permissions == config_permissions
    assert api_releases[0].model_dump()["can_select_ln_address"] is True
    assert "lightning_address_handler" not in api_releases[0].model_dump()
    assert not api_releases[1].can_select_ln_address
    settings.lnbits_ln_address_extension = "other"
    assert not (await get_extension_releases(ext_id))[0].can_select_ln_address
    settings.lnbits_ln_address_extension = ""
    installed.return_value = make_installable_extension(ext_id)
    assert not (await get_extension_releases(ext_id))[0].can_select_ln_address


@pytest.mark.anyio
@pytest.mark.usefixtures("app")
async def test_extension_api_installs_wasm_with_granted_permissions(
    tmp_path,
    settings,
    mocker,
):
    ext_id = f"wasm_{uuid4().hex[:8]}"
    release = make_extension_release(ext_id)
    granted_permissions = [
        ExtensionPermission(
            id="http.request",
            policies=[{"host": "https://api.example.com"}, "https://extra.example.com"],
        )
    ]
    create_data = CreateExtension(
        ext_id=ext_id,
        archive=release.archive,
        source_repo=release.source_repo,
        version=release.version,
        permissions=granted_permissions,
        use_for_lightning_addresses=True,
    )
    original_data_folder = settings.lnbits_data_folder
    original_extensions_path = settings.lnbits_extensions_path
    original_wasm_extensions_path = settings.lnbits_wasm_extensions_path
    register_wasm_routes_mock = mocker.patch(
        "lnbits.core.services.extensions.core_app_extra.register_new_wasm_ext_routes"
    )
    ensure_schedules_mock = mocker.patch(
        "lnbits.core.services.extensions.ensure_wasm_extension_schedules",
        mocker.AsyncMock(),
    )
    mocker.patch.object(
        InstallableExtension,
        "get_extension_release",
        mocker.AsyncMock(return_value=release),
    )
    mocker.patch.object(
        InstallableExtension,
        "download_archive",
        mocker.AsyncMock(),
    )

    try:
        settings.lnbits_data_folder = str(tmp_path / "data")
        settings.lnbits_extensions_path = str(tmp_path / "code")
        settings.lnbits_wasm_extensions_path = str(tmp_path / "wasm_extensions")
        _write_wasm_extension_archive(ext_id, release.version, settings)

        installed = await api_install_extension(create_data)
        stored = await get_installed_extension(ext_id)
    finally:
        await delete_installed_extension(ext_id=ext_id)
        settings.lnbits_data_folder = original_data_folder
        settings.lnbits_extensions_path = original_extensions_path
        settings.lnbits_wasm_extensions_path = original_wasm_extensions_path

    assert installed.code == ext_id
    assert installed.is_wasm is True
    assert settings.lnbits_ln_address_extension == ""
    assert stored is not None
    assert stored.permissions == [
        ExtensionPermission(
            id="http.request",
            description="Call example API.",
            policies=[{"host": "https://api.example.com"}, "https://extra.example.com"],
        )
    ]
    register_wasm_routes_mock.assert_called_once_with(ext_id)
    ensure_schedules_mock.assert_awaited_once_with(ext_id)


@pytest.fixture
async def install_address_handler(app, tmp_path, settings, mocker, monkeypatch):
    settings.lnbits_extensions_deactivate_all = False
    settings.lnbits_baseurl = "https://example.com"
    monkeypatch.setattr(settings, "lnbits_data_folder", str(tmp_path))
    monkeypatch.setattr(settings, "lnbits_wasm_extensions_path", str(tmp_path / "wasm"))
    mocker.patch.object(InstallableExtension, "download_archive", mocker.AsyncMock())
    installed = []

    async def install(ext_id, approve=False):
        release = make_extension_release(ext_id)
        mocker.patch.object(
            InstallableExtension,
            "get_extension_release",
            mocker.AsyncMock(return_value=release),
        )
        config = _wasm_config(ext_id)
        config.pop("permissions")
        config["wasm"]["exports"] = [
            {"name": name, "visibility": "public"} for name in ("address", "invoice")
        ]
        config["api_routes"] = [
            {
                "method": "GET",
                "path": "/well-known/{username}",
                "auth": "public",
                "export": "address",
                "lightning_address_handler": True,
            },
            {
                "method": "GET",
                "path": "/invoice/{username}",
                "auth": "public",
                "export": "invoice",
                "openapi": "invoice.json",
            },
        ]
        zip_path = tmp_path / "zips" / f"{ext_id}.zip"
        zip_path.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr(f"{ext_id}/config.json", json.dumps(config))
            archive.writestr(f"{ext_id}/extension.wasm", wat2wasm("(component)"))
            archive.writestr(f"{ext_id}/invoice.json", '{"x-lnbits-local-lnurl":true}')
        extension = await api_install_extension(
            CreateExtension(
                ext_id=ext_id,
                archive=release.archive,
                source_repo=release.source_repo,
                version=release.version,
                use_for_lightning_addresses=approve,
            )
        )

        installed.append(ext_id)
        return extension

    yield install
    for ext_id in installed:
        if await get_installed_extension(ext_id):
            await uninstall_extension(ext_id)


@pytest.mark.anyio
async def test_wasm_handler_install_approval(install_address_handler, settings):
    first, second = [f"wasm_{uuid4().hex[:8]}" for _ in range(2)]
    key = "lnbits_ln_address_extension"
    try:
        installed = await install_address_handler(first, approve=True)
        assert "ln_address_warning" not in installed.model_dump()
        assert settings.lnbits_ln_address_extension == first
        saved = await get_settings_field(key)
        assert saved and saved.value == first
        other = await install_address_handler(second, approve=True)
        assert other.ln_address_warning
        assert other.model_dump()["ln_address_warning"] is True
        assert settings.lnbits_ln_address_extension == first
        saved = await get_settings_field(key)
        assert saved and saved.value == first
        # Another admin may have saved a choice while the install was in flight.
        settings.lnbits_ln_address_extension = ""
        late = await install_address_handler(f"wasm_{uuid4().hex[:8]}", approve=True)
        assert late.ln_address_warning
        saved = await get_settings_field(key)
        assert saved and saved.value == first
    finally:
        await set_settings_field(key, "")
    settings.lnbits_ln_address_extension = ""
    await install_address_handler(second, approve=True)
    assert settings.lnbits_ln_address_extension == ""
    saved = await get_settings_field(key)
    assert saved and saved.value == ""


@pytest.mark.anyio
async def test_python_handler_install_selection(settings, mocker, app):
    key = "lnbits_ln_address_extension"
    route = {"from_path": "/.well-known/lnurlp", "redirect_to_path": "/pay"}

    async def install(code):
        release = make_extension_release(code)
        mocker.patch.object(
            InstallableExtension, "get_extension_release", return_value=release
        )
        mocker.patch(
            "lnbits.core.views.extension_api.install_extension",
            return_value=Extension(code=code, is_valid=True),
        )
        mocker.patch(
            "lnbits.core.views.extension_api.activate_extension",
            side_effect=lambda ext: settings.activate_extension_paths(
                ext.code, [route]
            ),
        )
        return await api_install_extension(
            CreateExtension(
                ext_id=code,
                archive=release.archive,
                source_repo=release.source_repo,
                version=release.version,
            )
        )

    try:
        await install("python_a")
        assert settings.lnbits_ln_address_extension == "python_a"
        saved = await get_settings_field(key)
        assert saved and saved.value == "python_a"
        assert (await install("python_b")).ln_address_warning
        assert settings.lnbits_ln_address_extension == "python_a"
        await set_settings_field(key, "")
        settings.lnbits_ln_address_extension = ""
        assert (await install("python_c")).ln_address_warning
        assert settings.lnbits_ln_address_extension == ""
    finally:
        await set_settings_field(key, "")


@pytest.mark.anyio
async def test_wasm_lightning_address_dispatch(
    install_address_handler, settings, mocker, http_client
):
    owner = f"wasm_{uuid4().hex[:8]}"
    await install_address_handler(owner)
    settings.lnbits_ln_address_extension = owner
    path = "/.well-known/lnurlp/Alice"
    callback = f"{settings.lnbits_baseurl}/api/v1/ext/{owner}/invoice/alice"
    pay = {
        "tag": "payRequest",
        "minSendable": 1000,
        "maxSendable": 100000,
        "metadata": '[["text/plain","Alice"],["text/identifier","alice@example.com"]]',
        "callback": callback,
    }
    invoke = mocker.patch(
        "lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export",
        side_effect=[
            pay,
            {"pr": "invoice"},
            {**pay, "callback": "https://other.example/pay"},
        ],
    )
    network = mocker.patch.object(lnurl, "_send_lnurl_request")
    response = await lnurl.request_lnurl_json(settings.lnbits_baseurl + path)
    assert response["callback"] == callback
    assert invoke.await_args.args == (owner, "address", {"username": "alice"})
    target = f"/api/v1/ext/{owner}/well-known/alice"
    assert invoke.await_args.kwargs["path"] == target
    assert not lnurl._is_local_lnurl_url(httpx.URL(settings.lnbits_baseurl + target))
    await lnurl.request_lnurl_json(callback, params={"amount": 21000})
    assert invoke.await_args.args == (
        owner,
        "invoice",
        {"username": "alice", "amount": "21000"},
    )
    network.assert_not_called()
    external = await http_client.get(path)
    assert external.json()["callback"] == "https://other.example/pay"


@pytest.mark.anyio
async def test_lightning_address_extension_selection(
    install_address_handler,
    settings,
    http_client,
    superuser_token,
    user_headers_from,
    mocker,
):
    headers = {"Authorization": f"Bearer {superuser_token}"}
    url = "/admin/api/v1/settings"
    path = "/.well-known/lnurlp/alice"
    first, second = [f"wasm_{uuid4().hex[:8]}" for _ in range(2)]
    python_ext = make_installable_extension(f"py_{uuid4().hex[:8]}")

    async def select(ext_id, auth=headers):
        return await http_client.put(
            url, headers=auth, json={"lnbits_ln_address_extension": ext_id}
        )

    await install_address_handler(first)
    await install_address_handler(second)
    assert settings.find_extension_redirect(path, []) is None
    await create_installed_extension(python_ext)
    try:
        settings.activate_extension_paths(
            python_ext.id,
            [{"from_path": "/.well-known/lnurlp", "redirect_to_path": "/pay"}],
        )
        assert settings.find_extension_redirect(path, []) is None
        assert (await select(python_ext.id)).status_code == 200
        assert settings.find_extension_redirect(path, []).ext_id == python_ext.id
        info = (await http_client.get(url, headers=headers)).json()
        assert info["ln_address_extensions"] == {
            python_ext.id: python_ext.name,
            first: "WASM Demo",
            second: "WASM Demo",
        }
        assert (await select(first, user_headers_from)).status_code == 403
        assert (await select("x" * 256)).status_code == 200
        assert settings.find_extension_redirect(path, []) is None
        assert (await select("x" * 257)).status_code == 400
        assert settings.lnbits_ln_address_extension == "x" * 256
        invoke = mocker.patch(
            "lnbits.core.wasm_ext.routes.api.invoke_wasm_extension_export",
            return_value=make_lnurl_pay_response().model_dump(mode="json"),
        )
        for ext_id in (first, python_ext.id, second):
            assert (await select(ext_id)).status_code == 200
            assert settings.find_extension_redirect(path, []).ext_id == ext_id
            if ext_id != python_ext.id:
                response = await http_client.get(path)
                assert response.json()["tag"] == "payRequest"
                assert invoke.await_args.args[0] == ext_id

        await api_deactivate_extension(second)
        assert settings.find_extension_redirect(path, []) is None
        info = (await http_client.get(url, headers=headers)).json()
        assert info["lnbits_ln_address_extension"] == second
        assert second not in info["ln_address_extensions"]
        assert (await select("")).status_code == 200
        assert settings.find_extension_redirect(path, []) is None

        await api_activate_extension(second)
        assert settings.find_extension_redirect(path, []) is None
        assert (await select(second)).status_code == 200
        assert settings.find_extension_redirect(path, []).ext_id == second
        await api_uninstall_extension(second)
        assert settings.find_extension_redirect(path, []) is None
        assert settings.lnbits_ln_address_extension == second
        assert (await select("")).status_code == 200
        assert settings.find_extension_redirect(path, []) is None
    finally:
        settings.deactivate_extension_paths(python_ext.id)
        await delete_installed_extension(ext_id=python_ext.id)


@pytest.mark.anyio
async def test_extension_api_wasm_runtime_limits_and_catalog_use_installed_metadata(
    tmp_path,
    settings,
    mocker,
):
    ext_id = f"wasm_{uuid4().hex[:8]}"
    py_ext_id = f"py_{uuid4().hex[:8]}"
    granted_permissions = [
        ExtensionPermission(
            id="http.request",
            description="Call example API.",
            policies=[{"host": "https://api.example.com"}],
        )
    ]
    original_extensions_path = settings.lnbits_extensions_path
    original_wasm_extensions_path = settings.lnbits_wasm_extensions_path

    try:
        settings.lnbits_extensions_path = str(tmp_path)
        settings.lnbits_wasm_extensions_path = str(tmp_path / "wasm_extensions")
        _write_installed_wasm_config(ext_id, settings.wasm_extensions_dir)
        await create_installed_extension(
            InstallableExtension(
                id=ext_id,
                name="WASM Demo",
                version="1.0.0",
                active=True,
                permissions=granted_permissions,
                wasm_runtime_limits={"wasm_runtime_max_execution_ms": 1234},
            )
        )
        await create_installed_extension(make_installable_extension(py_ext_id))

        runtime_extensions = await api_get_wasm_runtime_limit_extensions()
        wasm_info = next(info for info in runtime_extensions if info.id == ext_id)

        updated_info = await api_update_wasm_runtime_limits(
            ext_id,
            WasmRuntimeLimitsUpdate(
                limits={
                    "wasm_runtime_max_execution_ms": "2345",
                    "wasm_runtime_max_fuel": 0,
                    "wasm_runtime_transaction_timeout_ms": "750",
                    "wasm_runtime_transaction_lock_timeout_ms": 1500,
                }
            ),
        )
        stored = await get_installed_extension(ext_id)

        mocker.patch.object(
            InstallableExtension,
            "get_installable_extensions",
            mocker.AsyncMock(
                return_value=[
                    make_installable_extension(ext_id),
                    make_installable_extension(py_ext_id),
                ]
            ),
        )
        catalog = await extensions(AccountId(id=uuid4().hex))
    finally:
        await delete_installed_extension(ext_id=ext_id)
        await delete_installed_extension(ext_id=py_ext_id)
        settings.lnbits_extensions_path = original_extensions_path
        settings.lnbits_wasm_extensions_path = original_wasm_extensions_path

    assert wasm_info.wasm_runtime_limits == {"wasm_runtime_max_execution_ms": 1234}
    assert py_ext_id not in {info.id for info in runtime_extensions}
    assert updated_info.wasm_runtime_limits == {
        "wasm_runtime_max_execution_ms": 2345,
        "wasm_runtime_max_fuel": 0,
        "wasm_runtime_transaction_timeout_ms": 750,
        "wasm_runtime_transaction_lock_timeout_ms": 1500,
    }
    assert stored is not None
    assert stored.wasm_runtime_limits == updated_info.wasm_runtime_limits

    catalog_item = next(item for item in catalog if item["id"] == ext_id)
    assert catalog_item["isWasm"] is True
    assert catalog_item["icon"] == wasm_extension_icon_url(ext_id)
    assert catalog_item["permissions"] == [
        dict(permission) for permission in granted_permissions
    ]


@pytest.mark.anyio
async def test_extension_api_admin_updates_wasm_extension_permission_limits(
    tmp_path,
    settings,
):
    ext_id = f"wasm_{uuid4().hex[:8]}"
    original_extensions_path = settings.lnbits_extensions_path
    original_wasm_extensions_path = settings.lnbits_wasm_extensions_path
    manifest_permissions = [
        {"id": "ext.storage.transaction"},
        {
            "id": "ext.storage.append_public",
            "description": "Append public messages.",
            "policies": [
                {
                    "table": "messages",
                    "source_table": "conversations",
                    "source_id_field": "conversation_id",
                    "allowed_fields": ["body"],
                    "max_rows_per_source": 100,
                }
            ],
        },
    ]
    installed_permissions = [
        ExtensionPermission.model_validate(permission)
        for permission in manifest_permissions
    ]
    updated_permissions = [
        ExtensionPermission(
            id="ext.storage.append_public",
            policies=[
                {
                    "table": "messages",
                    "source_table": "conversations",
                    "source_id_field": "conversation_id",
                    "allowed_fields": ["body"],
                    "max_rows_per_source": 1000,
                }
            ],
        )
    ]

    try:
        settings.lnbits_extensions_path = str(tmp_path)
        settings.lnbits_wasm_extensions_path = str(tmp_path / "wasm_extensions")
        _write_installed_wasm_config(
            ext_id,
            settings.wasm_extensions_dir,
            permissions=manifest_permissions,
        )
        await create_installed_extension(
            InstallableExtension(
                id=ext_id,
                name="WASM Demo",
                version="1.0.0",
                active=True,
                permissions=installed_permissions,
            )
        )

        response = await api_update_extension_permissions(
            ext_id,
            ExtensionPermissionsUpdate(permissions=updated_permissions),
        )
        stored = await get_installed_extension(ext_id)
    finally:
        await delete_installed_extension(ext_id=ext_id)
        settings.lnbits_extensions_path = original_extensions_path
        settings.lnbits_wasm_extensions_path = original_wasm_extensions_path

    assert response.extension_permissions == [
        ExtensionPermission(
            id="ext.storage.append_public",
            description="Append public messages.",
            policies=[
                {
                    "table": "messages",
                    "source_table": "conversations",
                    "source_id_field": "conversation_id",
                    "allowed_fields": ["body"],
                    "max_rows_per_source": 1000,
                }
            ],
        )
    ]
    assert stored is not None
    assert stored.permissions == response.extension_permissions


@pytest.mark.anyio
async def test_extension_api_admin_grants_messaging_per_channel(
    tmp_path, settings, monkeypatch, http_client, superuser_token, user_headers_from
):
    ext_id = f"wasm_{uuid4().hex[:8]}"
    monkeypatch.setattr(settings, "lnbits_wasm_extensions_path", str(tmp_path))
    grants = [
        {"id": "messaging.send_email"},
        {"id": "messaging.send_telegram_message"},
        {"id": "messaging.send_nostr_dm"},
    ]
    _write_installed_wasm_config(ext_id, settings.wasm_extensions_dir, grants)
    await create_installed_extension(make_installable_extension(ext_id))
    url = f"/api/v1/extension/{ext_id}/permissions"
    admin = {"Authorization": f"Bearer {superuser_token}"}
    try:
        denied = await http_client.put(
            url, headers=user_headers_from, json={"permissions": grants}
        )
        assert denied.status_code == 403
        for selected in (grants, grants[:1], []):
            response = await http_client.put(
                url, headers=admin, json={"permissions": selected}
            )
            assert response.status_code == 200
            installed = await get_installed_extension(ext_id)
            assert installed and not installed.is_admin_only
            assert {p.id for p in installed.permissions} == {p["id"] for p in selected}
    finally:
        await delete_installed_extension(ext_id=ext_id)


@pytest.mark.anyio
async def test_extension_api_approves_and_revokes_nostr_publication(
    tmp_path,
    settings,
    monkeypatch,
    http_client,
    superuser_token,
    user_headers_from,
    mocker,
):
    ext_id = f"wasm_{uuid4().hex[:8]}"
    monkeypatch.setattr(settings, "lnbits_wasm_extensions_path", str(tmp_path))
    grant = {"id": "nostr.publish"}
    _write_installed_wasm_config(ext_id, settings.wasm_extensions_dir, [grant])
    await create_installed_extension(make_installable_extension(ext_id))
    url = f"/api/v1/extension/{ext_id}/permissions"
    admin = {"Authorization": f"Bearer {superuser_token}"}
    event = sdk.EventBuilder(sdk.Kind(1), "hello").sign_with_keys(sdk.Keys.generate())
    relay = "wss://relay.example"
    connect = mocker.patch("lnbits.core.wasm_ext.client.nostr.safe_websocket")
    connection = connect.return_value
    socket = connection.__aenter__.return_value
    socket.recv = mocker.AsyncMock(
        return_value=json.dumps(["OK", event.id().to_hex(), True, ""])
    )
    socket.send = mocker.AsyncMock()

    async def publish():
        installed = await get_installed_extension(ext_id)
        assert installed and not installed.is_admin_only
        api = ExtensionAPIHost(
            ExtensionHostAPI(ext_id, installed.permissions, user_id="alice")
        )
        return await api.invoke(
            "nostr.publish_event", {"eventJson": event.as_json(), "relays": [relay]}
        )

    try:
        body = {"permissions": [grant]}
        denied = await http_client.put(url, headers=user_headers_from, json=body)
        assert denied.status_code == 403
        with pytest.raises(PermissionError, match="nostr.publish"):
            await publish()
        approved = await http_client.put(url, headers=admin, json=body)
        assert approved.status_code == 200
        assert await publish() == {
            "eventId": event.id().to_hex(),
            "results": [{"relay": relay, "status": "accepted"}],
        }
        revoked = await http_client.put(url, headers=admin, json={"permissions": []})
        assert revoked.status_code == 200
        with pytest.raises(PermissionError, match="nostr.publish"):
            await publish()
        connect.assert_called_once()
        connection.__aexit__.assert_awaited_once()
    finally:
        await delete_installed_extension(ext_id=ext_id)


@pytest.mark.anyio
async def test_extension_api_admin_manages_http_origins(
    tmp_path, settings, monkeypatch, http_client, superuser_token, user_headers_from
):
    ext_id = f"wasm_{uuid4().hex[:8]}"
    monkeypatch.setattr(settings, "lnbits_wasm_extensions_path", str(tmp_path))
    _write_installed_wasm_config(ext_id, settings.wasm_extensions_dir)
    declared = {"host": "https://api.example.com"}
    extra = {"host": "https://hooks.example.com:8443"}
    permission = ExtensionPermission(id="http.request", policies=[declared])
    await create_installed_extension(
        InstallableExtension(
            id=ext_id,
            name="WASM Demo",
            version="1.0.0",
            active=True,
            permissions=[permission],
        )
    )
    url = f"/api/v1/extension/{ext_id}/permissions"
    admin = {"Authorization": f"Bearer {superuser_token}"}

    async def update(headers, hosts, allow_any=False):
        return await http_client.put(
            url,
            headers=headers,
            json={
                "permissions": [
                    {
                        "id": "http.request",
                        "policies": hosts,
                        "allow_any_https": allow_any,
                    }
                ]
            },
        )

    try:
        assert (await update(user_headers_from, [extra])).status_code == 403
        assert (await update(user_headers_from, [], True)).status_code == 403
        assert (await update(admin, ["https://*.example.com"])).status_code == 400
        stored = await get_installed_extension(ext_id)
        assert stored and stored.permissions == [permission]
        for hosts, enabled in (
            ([declared, extra], False),
            ([declared, extra], True),
            ([declared, extra], False),
            ([extra], False),
            ([], True),
            ([], False),
            ([declared], False),
        ):
            response = await update(admin, hosts, enabled)
            assert response.status_code == 200
            grant = response.json()["extension_permissions"][0]
            assert grant["description"] == "Call example API."
            assert grant["policies"] == hosts
            assert grant.get("allow_any_https", False) is enabled
            stored = await get_installed_extension(ext_id)
            assert stored and stored.permissions[0].model_dump() == grant
    finally:
        await delete_installed_extension(ext_id=ext_id)


@pytest.mark.anyio
async def test_extension_api_admin_updates_scheduler_job_limits(
    tmp_path, settings, monkeypatch, http_client, superuser_token
):
    ext_id = f"wasm_{uuid4().hex[:8]}"
    monkeypatch.setattr(settings, "lnbits_wasm_extensions_path", str(tmp_path))
    permission = ExtensionPermission(
        id="scheduler.user",
        policies=[{"handler": "check", "cron_expression": "*/10 * * * *"}],
    )
    config = _wasm_config(ext_id, permissions=[permission.model_dump()])
    config["wasm"]["exports"] = [{"name": "check", "visibility": "event"}]
    config_dir = settings.wasm_extensions_dir / ext_id
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    await create_installed_extension(
        InstallableExtension(
            id=ext_id,
            name="WASM Demo",
            version="1.0.0",
            active=True,
            permissions=[permission],
        )
    )
    try:
        for limit in (20, 1):
            assert permission.policies is not None
            permission.policies[0]["max_jobs_per_user"] = limit
            response = await http_client.put(
                f"/api/v1/extension/{ext_id}/permissions",
                json={"permissions": [permission.model_dump()]},
                headers={"Authorization": f"Bearer {superuser_token}"},
            )
            assert response.status_code == 200
            grants = response.json()["extension_permissions"]
            assert grants[0]["policies"][0]["max_jobs_per_user"] == limit
            stored = await get_installed_extension(ext_id)
            assert (
                stored and [item.model_dump() for item in stored.permissions] == grants
            )
    finally:
        await delete_installed_extension(ext_id=ext_id)


@pytest.mark.anyio
async def test_extension_api_pay_to_enable_and_catalog_views(mocker, admin_user):
    regular_user = await create_user_account(
        Account(
            id=uuid4().hex,
            username=f"user_{uuid4().hex[:8]}",
            email=f"user_{uuid4().hex[:8]}@lnbits.com",
        )
    )
    admin_account = await get_account(admin_user.id)
    assert admin_account is not None
    admin_wallet = await create_wallet(
        user_id=admin_account.id, wallet_name="extension sales"
    )

    ext_id = f"paid_{uuid4().hex[:8]}"
    await create_installed_extension(
        make_installable_extension(
            ext_id,
            pay_to_enable=PayToEnableInfo(
                required=True, amount=10, wallet=admin_wallet.id
            ),
        )
    )

    updated = await api_update_pay_to_enable(
        ext_id,
        PayToEnableInfo(required=True, amount=21, wallet=admin_wallet.id),
        account=admin_account,
    )
    assert updated.success is True
    stored_extension = await get_installed_extension(ext_id)
    assert stored_extension is not None
    assert stored_extension.meta is not None
    assert stored_extension.meta.pay_to_enable is not None
    assert stored_extension.meta.pay_to_enable.amount == 21

    enable_invoice = await create_wallet_invoice(
        admin_wallet.id, CreateInvoice(out=False, amount=21, memo="enable extension")
    )
    mocker.patch(
        "lnbits.core.views.extension_api.create_invoice",
        mocker.AsyncMock(return_value=enable_invoice),
    )
    invoice_response = await get_pay_to_enable_invoice(
        ext_id,
        PayToEnableInfo(amount=21),
        account_id=AccountId(id=regular_user.id),
    )
    assert invoice_response["payment_hash"] == enable_invoice.payment_hash

    user_ext = await get_user_extension(regular_user.id, ext_id)
    assert user_ext is not None
    assert user_ext.extra is not None
    assert user_ext.extra.payment_hash_to_enable == enable_invoice.payment_hash

    mocker.patch(
        "lnbits.core.views.extension_api.get_valid_extensions",
        mocker.AsyncMock(return_value=[Extension(code=ext_id, is_valid=True)]),
    )
    mocker.patch(
        "lnbits.core.views.extension_api.check_transaction_status",
        mocker.AsyncMock(return_value=SimpleNamespace(paid=True)),
    )

    enabled = await api_enable_extension(ext_id, AccountId(id=regular_user.id))
    assert enabled.success is True
    user_ext = await get_user_extension(regular_user.id, ext_id)
    assert user_ext is not None
    assert user_ext.active is True
    assert user_ext.extra == UserExtensionInfo(
        payment_hash_to_enable=enable_invoice.payment_hash,
        paid_to_enable=True,
    )

    disabled = await api_disable_extension(ext_id, AccountId(id=regular_user.id))
    assert disabled.success is True
    disabled_again = await api_disable_extension(ext_id, AccountId(id=regular_user.id))
    assert disabled_again.success is True
    assert "already disabled" in disabled_again.message

    mocker.patch(
        "lnbits.core.views.extension_api.get_valid_extensions",
        mocker.AsyncMock(
            return_value=[
                Extension(code=ext_id, is_valid=True, name="Paid Extension"),
                Extension(code="other", is_valid=True),
            ]
        ),
    )
    visible_extensions = await api_get_user_extensions(AccountId(id=regular_user.id))
    assert [ext.code for ext in visible_extensions] == [ext_id]

    catalog_entry = make_installable_extension(
        ext_id,
        pay_to_enable=PayToEnableInfo(required=True, amount=21, wallet=admin_wallet.id),
    )
    mocker.patch.object(
        InstallableExtension,
        "get_installable_extensions",
        mocker.AsyncMock(return_value=[catalog_entry]),
    )
    catalog = await extensions(AccountId(id=regular_user.id))
    catalog_item = next(item for item in catalog if item["id"] == ext_id)
    assert catalog_item["payToEnable"]["wallet"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("restriction", ["package", "setting"])
async def test_admin_only_extension_enable_rejects_users_before_side_effects(
    app, mocker, settings: Settings, admin_user, restriction: str
):
    ext_id = f"admin_{uuid4().hex[:8]}"
    user_id = uuid4().hex
    ext = make_installable_extension(ext_id, admin_only=restriction == "package")
    settings.lnbits_admin_extensions = [ext_id] if restriction == "setting" else []
    await create_installed_extension(ext)
    create_invoice = mocker.patch("lnbits.core.views.extension_api.create_invoice")
    try:
        with pytest.raises(HTTPException) as enable_error:
            await api_enable_extension(ext_id, AccountId(id=user_id))
        assert enable_error.value.status_code == 403
        with pytest.raises(HTTPException) as invoice_error:
            await get_pay_to_enable_invoice(
                ext_id, PayToEnableInfo(amount=21), AccountId(id=user_id)
            )
        assert invoice_error.value.status_code == 403
        create_invoice.assert_not_awaited()
        assert await get_user_extension(user_id, ext_id) is None

        result = await api_enable_extension(ext_id, AccountId(id=admin_user.id))
        assert result.success
    finally:
        await delete_installed_extension(ext_id=ext_id)


@pytest.mark.anyio
@pytest.mark.parametrize("existing_row", [False, True])
@pytest.mark.parametrize("pay_to_enable", [False, True])
async def test_admin_extension_user_access(
    app,
    http_client,
    superuser_token,
    user_headers_from,
    from_user,
    pay_to_enable,
    existing_row,
):
    ext = make_installable_extension(
        f"restricted_{uuid4().hex[:8]}",
        admin_only=True,
        pay_to_enable=PayToEnableInfo(required=pay_to_enable, amount=21),
    )
    await create_installed_extension(ext)
    regular = await create_user_account(
        Account(id=uuid4().hex, username=f"grant_{uuid4().hex[:8]}")
    )
    admin = {"Authorization": f"Bearer {superuser_token}"}
    url = f"/api/v1/extension/{ext.id}/allowed-users"
    try:
        assert (
            await http_client.get(url, headers=user_headers_from)
        ).status_code == 403
        assert (
            await http_client.put(
                url, headers=user_headers_from, json={"user": from_user.id}
            )
        ).status_code == 403
        assert (await http_client.get(url, headers=admin)).json() == []
        if existing_row:
            await db.execute(
                """INSERT INTO extensions ("user", extension, active)
                   VALUES (:user, :ext, false)""",
                {"user": regular.id, "ext": ext.id},
            )
        assert regular.username
        for identifier in (regular.username.upper(), regular.id):
            assert (
                await http_client.put(url, headers=admin, json={"user": identifier})
            ).status_code == 200
        grants = (await http_client.get(url, headers=admin)).json()
        assert len(grants) == 1 and grants[0]["label"] == regular.username
        assert regular.id not in str(grants)
        await delete_installed_extension(ext_id=ext.id)
        await create_installed_extension(ext)
        assert (await http_client.get(url, headers=admin)).json() == grants
        entry = await get_user_extension(regular.id, ext.id)
        assert entry and entry.admin_access_granted and entry.active != pay_to_enable
        assert (
            await check_user_extension_access(regular.id, ext.id)
        ).success != pay_to_enable
        owner_id = sha256s(regular.id)
        assert await get_user_extension(extension=ext.id, owner_id=owner_id) == entry
        assert (
            await get_user_extension(extension=ext.id + "_other", owner_id=owner_id)
            is None
        )
        if pay_to_enable:
            with pytest.raises(PermissionError):
                await _check_admin_extension_owner(ext.id, None, owner_id)
        else:
            await _check_admin_extension_owner(ext.id, None, owner_id)
            account = await get_account(regular.id)
            assert account
            account.activated = False
            await update_account(account)
            with pytest.raises(PermissionError):
                await _check_admin_extension_owner(ext.id, None, owner_id)
            account.activated = True
            await update_account(account)
        revoke_url = url + "/" + grants[0]["reference"]
        assert (
            await http_client.delete(revoke_url, headers=user_headers_from)
        ).status_code == 403
        assert (await http_client.delete(revoke_url, headers=admin)).status_code == 200
        # A concurrent update that loaded the old row cannot restore the grant.
        entry.active = True
        await update_user_extension(entry)
        assert not (await check_user_extension_access(regular.id, ext.id)).success
        with pytest.raises(PermissionError):
            await _check_admin_extension_owner(ext.id, None, owner_id)
        assert (await http_client.get(url, headers=admin)).json() == []
    finally:
        await delete_installed_extension(ext_id=ext.id)


@pytest.mark.anyio
@pytest.mark.parametrize("installed_admin_only", [True, False])
async def test_extension_catalog_uses_installed_admin_only_policy(
    app, mocker, installed_admin_only: bool
):
    ext_id = f"admin_{uuid4().hex[:8]}"
    ext = make_installable_extension(ext_id, admin_only=installed_admin_only)
    await create_installed_extension(ext)
    catalog_ext = make_installable_extension(
        ext_id, admin_only=not installed_admin_only
    )
    assert catalog_ext.meta
    catalog_ext.meta.latest_release = catalog_ext.meta.installed_release
    catalog_ext.meta.installed_release = None
    mocker.patch.object(
        InstallableExtension, "get_installable_extensions", return_value=[catalog_ext]
    )
    try:
        catalog = await extensions(AccountId(id=uuid4().hex))
        entry = next(item for item in catalog if item["id"] == ext_id)
        assert entry["isAdminOnly"] == installed_admin_only
    finally:
        await delete_installed_extension(ext_id=ext_id)


@pytest.mark.anyio
async def test_extension_api_activate_uninstall_install_invoice_and_cleanup(mocker):
    base_ext = f"base_{uuid4().hex[:8]}"
    dependent_ext = f"dependent_{uuid4().hex[:8]}"
    uninstall_ext = f"uninstall_{uuid4().hex[:8]}"
    db_ext = f"db_{uuid4().hex[:8]}"

    await create_installed_extension(make_installable_extension(base_ext))
    await create_installed_extension(
        make_installable_extension(dependent_ext, dependencies=[base_ext])
    )
    await create_installed_extension(make_installable_extension(uninstall_ext))

    mocker.patch(
        "lnbits.core.views.extension_api.get_valid_extensions",
        mocker.AsyncMock(
            return_value=[
                Extension(code=base_ext, is_valid=True, name="Base"),
                Extension(code=dependent_ext, is_valid=True, name="Dependent"),
                Extension(code=uninstall_ext, is_valid=True, name="Remove"),
            ]
        ),
    )

    with pytest.raises(HTTPException, match="depends on this one"):
        await api_uninstall_extension(base_ext)

    uninstall_mock = mocker.patch(
        "lnbits.core.views.extension_api.uninstall_extension", mocker.AsyncMock()
    )
    uninstalled = await api_uninstall_extension(uninstall_ext)
    assert uninstalled.success is True
    uninstall_mock.assert_awaited_once_with(uninstall_ext)

    mocker.patch(
        "lnbits.core.views.extension_api.get_valid_extension",
        mocker.AsyncMock(return_value=Extension(code=base_ext, is_valid=True)),
    )
    activate_mock = mocker.patch(
        "lnbits.core.views.extension_api.activate_extension", mocker.AsyncMock()
    )
    deactivate_mock = mocker.patch(
        "lnbits.core.views.extension_api.deactivate_extension", mocker.AsyncMock()
    )
    activated = await api_activate_extension(base_ext)
    assert activated.success is True
    deactivated = await api_deactivate_extension(base_ext)
    assert deactivated.success is True
    activate_mock.assert_awaited_once()
    deactivate_mock.assert_awaited_once()

    owner = await create_user_account(
        Account(
            id=uuid4().hex,
            username=f"user_{uuid4().hex[:8]}",
            email=f"user_{uuid4().hex[:8]}@lnbits.com",
        )
    )
    wallet = owner.wallets[0]
    install_invoice = await create_wallet_invoice(
        wallet.id, CreateInvoice(out=False, amount=33, memo="install extension")
    )
    release = make_extension_release(base_ext, version="2.0.0")
    payment_info = ReleasePaymentInfo(
        amount=33,
        pay_link=release.pay_link,
        payment_hash=install_invoice.payment_hash,
        payment_request=install_invoice.bolt11,
    )
    mocker.patch.object(
        InstallableExtension,
        "get_extension_release",
        mocker.AsyncMock(return_value=release),
    )
    mocker.patch.object(
        ExtensionRelease,
        "fetch_release_payment_info",
        mocker.AsyncMock(return_value=payment_info),
    )
    invoice = await get_pay_to_install_invoice(
        base_ext,
        CreateExtension(
            ext_id=base_ext,
            archive=release.archive,
            source_repo=release.source_repo,
            version=release.version,
            cost_sats=33,
        ),
    )
    assert invoice.payment_hash == install_invoice.payment_hash

    await update_migration_version(None, db_ext, 1)
    drop_mock = mocker.patch(
        "lnbits.core.views.extension_api.drop_extension_db", mocker.AsyncMock()
    )
    deleted = await delete_extension_db(db_ext)
    assert deleted.success is True
    drop_mock.assert_awaited_once_with(ext_id=db_ext)
    assert await get_db_version(db_ext) is None


@pytest.mark.anyio
async def test_extension_api_review_endpoints(mocker, settings):
    ext_id = f"review_{uuid4().hex[:8]}"
    reviews_base = "https://reviews.example.com/api/v1/test"
    settings.lnbits_extensions_reviews_url = reviews_base
    tags_url = f"{reviews_base}/tags"
    reviews_url = f"{reviews_base}/reviews/{ext_id}?offset=0&limit=5"
    create_review_url = f"{reviews_base}/reviews"
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": f"/api/v1/extension/reviews/{ext_id}",
            "query_string": b"offset=0&limit=5",
            "headers": [],
        }
    )
    mock_client = _MockHTTPClient(
        {
            tags_url: _MockHTTPResponse(
                json_data=[{"tag": "good", "avg_rating": 900, "review_count": 3}]
            ),
            reviews_url: _MockHTTPResponse(
                json_data={
                    "data": [
                        {
                            "id": "1",
                            "name": "Alice",
                            "tag": "good",
                            "rating": 950,
                            "comment": "solid",
                        }
                    ],
                    "total": 1,
                }
            ),
            create_review_url: _MockHTTPResponse(
                json_data={
                    "payment_hash": f"hash_{uuid4().hex[:8]}",
                    "payment_request": "lnbc1review",
                }
            ),
        }
    )
    mocker.patch(
        "lnbits.core.views.extension_api.httpx.AsyncClient", return_value=mock_client
    )

    tags = await get_extension_reviews_tags()
    assert tags[0].tag == "good"

    reviews = await get_extension_reviews(ext_id, request)
    assert reviews.total == 1
    assert reviews.data[0].comment == "solid"

    payment_request = await create_extension_review(
        CreateExtensionReview(tag=ext_id, name="Alice", rating=900, comment="Great")
    )
    assert payment_request.payment_hash.startswith("hash_")


def _write_wasm_extension_archive(
    ext_id: str,
    version: str,
    settings,
    permissions: list[dict] | None = None,
) -> None:
    zip_path = Path(settings.lnbits_data_folder, "zips", f"{ext_id}.zip")
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    config = _wasm_config(ext_id, permissions=permissions)
    root = f"{ext_id}-{version}"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(f"{root}/config.json", json.dumps(config))
        archive.writestr(f"{root}/{config['wasm']['module']}", wat2wasm("(component)"))


def _write_installed_wasm_config(
    ext_id: str,
    wasm_extensions_path,
    permissions: list[dict] | None = None,
) -> None:
    config_dir = wasm_extensions_path / ext_id
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps(_wasm_config(ext_id, permissions=permissions)),
        encoding="utf-8",
    )


def _wasm_config(ext_id: str, permissions: list[dict] | None = None) -> dict:
    return {
        "id": ext_id,
        "name": "WASM Demo",
        "short_description": "WASM extension",
        "version": "1.0.0",
        "extension_type": "wasm",
        "wasm": {"module": "extension.wasm"},
        "permissions": permissions
        or [
            {
                "id": "http.request",
                "description": "Call example API.",
                "policies": [{"host": "https://api.example.com"}],
            }
        ],
    }
