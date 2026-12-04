import hashlib
import socket

import httpx
import pytest
from pytest_mock.plugin import MockerFixture

from lnbits.app import build_all_installed_extensions_list
from lnbits.core.models.extensions import (
    ExtensionConfig,
    ExtensionDownloadError,
    ExtensionManifestType,
    ExtensionMeta,
    ExtensionRelease,
    GitHubRelease,
    InstallableExtension,
    Manifest,
    github_api_get,
)
from lnbits.settings import Settings
from lnbits.utils.safe_http import UnsafeHttpDestinationError
from tests.helpers import make_extension_release, make_installable_extension


@pytest.mark.anyio
async def test_download_archive_preserves_cached_zip_when_oversized(
    tmp_path, safe_http_mock, settings: Settings
):
    settings.lnbits_max_extension_archive_size_mb = 1
    _, handler = safe_http_mock
    content = b"x" * (1024 * 1024 + 1)
    handler.side_effect = [httpx.Response(200, stream=httpx.ByteStream(content))]
    archive = tmp_path / "extension.zip"
    archive.write_bytes(b"previous archive")
    extension = make_installable_extension("demo")

    with pytest.raises(
        ExtensionDownloadError, match="Cannot fetch extension archive"
    ) as error:
        await extension.download_archive(archive_path=archive)

    assert isinstance(error.value.__cause__, ValueError)
    assert str(error.value.__cause__) == "Extension archive exceeds 1 MB"
    assert archive.read_bytes() == b"previous archive"
    assert list(tmp_path.iterdir()) == [archive]


def _extension_config_payload() -> dict:
    return {
        "name": "Test Extension",
        "short_description": "Test extension metadata",
        "min_lnbits_version": None,
        "max_lnbits_version": None,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("lookup", ["releases", "update", "default_install"])
async def test_release_prices_are_only_fetched_for_interactive_requests(
    settings: Settings,
    mocker: MockerFixture,
    tmp_path,
    monkeypatch,
    lookup,
    safe_http_mock,
):
    manifest_url = "https://example.com/extensions.json"
    settings.lnbits_extensions_manifests = [manifest_url]
    settings.lnbits_wasm_extensions_manifests = []
    ext = make_installable_extension("paidext")
    assert ext.meta and ext.meta.installed_release
    ext.meta.installed_release.source_repo = manifest_url
    pay_link = "https://example.com/pay"
    manifest = Manifest.model_validate(
        {
            "extensions": [
                {
                    "id": ext.id,
                    "name": ext.name,
                    "version": "2.0.0",
                    "archive": "https://example.com/paidext.zip",
                    "hash": "release-hash",
                    "pay_link": pay_link,
                }
            ]
        }
    )
    mocker.patch.object(InstallableExtension, "fetch_manifest", return_value=manifest)
    resolver, handler = safe_http_mock
    handler.side_effect = [httpx.Response(200, json={"amount": 100})]

    release: ExtensionRelease | None
    if lookup == "releases":
        releases = await InstallableExtension.get_extension_releases(ext.id)
        assert len(releases) == 1
        release = releases[0]
    elif lookup == "update":
        release = await ext.find_latest_compatible_release()
    else:
        monkeypatch.setattr(settings, "lnbits_extensions_path", str(tmp_path / "code"))
        monkeypatch.setattr(
            settings, "lnbits_wasm_extensions_path", str(tmp_path / "wasm")
        )
        settings.lnbits_extensions_default_install = [ext.id]
        mocker.patch("lnbits.app.get_installed_extensions", return_value=[])
        extensions = await build_all_installed_extensions_list()
        assert len(extensions) == 1
        assert extensions[0].meta
        release = extensions[0].meta.installed_release

    assert release
    assert release.version == "2.0.0"
    assert release.pay_link == pay_link
    if lookup == "releases":
        assert release.cost_sats == 100
        handler.assert_called_once()
        assert handler.call_args.args[0].url.path == "/pay"
    else:
        assert release.cost_sats is None
        resolver.assert_not_awaited()


@pytest.mark.anyio
async def test_get_installable_extensions_loads_wasm_manifests(
    settings: Settings, mocker: MockerFixture
):
    regular_manifest_url = "https://example.com/extensions.json"
    wasm_manifest_url = "https://example.com/wasm-extensions.json"
    settings.lnbits_extensions_manifests = [regular_manifest_url]
    settings.lnbits_wasm_extensions_manifests = [
        wasm_manifest_url,
        regular_manifest_url,
    ]
    fetch_manifest = mocker.patch.object(
        InstallableExtension,
        "fetch_manifest",
        mocker.AsyncMock(
            side_effect=[
                Manifest(),
                Manifest.model_validate(
                    {
                        "extensions": [
                            {
                                "id": "tips",
                                "name": "Tips",
                                "version": "0.1.4",
                                "archive": "https://example.com/tips.zip",
                                "hash": "tips-hash",
                            }
                        ]
                    }
                ),
            ]
        ),
    )

    extensions = await InstallableExtension._get_installable_extensions()

    assert [extension.id for extension in extensions] == ["tips"]
    assert extensions[0].meta
    assert extensions[0].meta.latest_release
    assert extensions[0].meta.latest_release.manifest_type == ExtensionManifestType.WASM
    assert [call.args[0] for call in fetch_manifest.await_args_list] == [
        regular_manifest_url,
        wasm_manifest_url,
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "release_order",
    [
        ("old", "latest"),
        ("latest", "old"),
        ("future", "latest"),
        ("latest", "future"),
        ("old", "latest", "same_version"),
        ("paid", "latest"),
        ("latest", "paid"),
    ],
)
async def test_installable_extension_display_uses_selected_release(
    settings: Settings, mocker: MockerFixture, release_order: tuple[str, ...]
):
    manifest_url = "https://example.com/extensions.json"
    settings.version = "1.6.2"
    settings.lnbits_extensions_manifests = [manifest_url]
    settings.lnbits_wasm_extensions_manifests = []
    releases = {
        "old": {"version": "0.3.1", "max_lnbits_version": "0.11.0"},
        "latest": {"version": "1.3.2"},
        "future": {"version": "2.0.0", "min_lnbits_version": "99.0.0"},
        "same_version": {"version": "1.3.2"},
        "paid": {"version": "1.0.0", "pay_link": "https://example.com/pay"},
    }
    manifest = Manifest.parse_obj(
        {
            "featured": ["lnurlp"],
            "categories": {"tools": ["lnurlp"]},
            "extensions": [
                {
                    "id": "lnurlp",
                    "name": f"{key} name",
                    "short_description": f"{key} description",
                    "icon": f"https://example.com/{key}.png",
                    "archive": f"https://example.com/{key}.zip",
                    "hash": f"{key}-hash",
                    **releases[key],
                }
                for key in release_order
            ],
        }
    )
    mocker.patch.object(
        InstallableExtension, "fetch_manifest", mocker.AsyncMock(return_value=manifest)
    )

    extensions = await InstallableExtension._get_installable_extensions()

    assert len(extensions) == 1
    extension = extensions[0]
    assert extension.meta
    assert extension.meta.latest_release
    assert extension.meta.latest_release.version == "1.3.2"
    assert extension.meta.latest_release.archive == "https://example.com/latest.zip"
    assert extension.name == "latest name"
    assert extension.short_description == "latest description"
    assert extension.icon == "https://example.com/latest.png"
    assert extension.meta.featured is True
    assert extension.meta.categories == ["tools"]
    assert extension.meta.has_free_release is True
    assert bool(extension.meta.has_paid_release) == ("paid" in release_order)


@pytest.mark.anyio
@pytest.mark.parametrize("first_source", ["explicit", "github"])
@pytest.mark.parametrize("latest_source", ["explicit", "github"])
async def test_installable_extension_display_merges_manifest_sources(
    settings: Settings,
    mocker: MockerFixture,
    first_source: str,
    latest_source: str,
):
    second_source = "github" if first_source == "explicit" else "explicit"
    manifest_urls = {
        source: f"https://example.com/{source}.json"
        for source in [first_source, second_source]
    }
    settings.lnbits_extensions_manifests = list(manifest_urls.values())
    settings.lnbits_wasm_extensions_manifests = []
    versions = {
        source: "1.3.2" if source == latest_source else "1.0.0"
        for source in manifest_urls
    }
    manifests = {
        manifest_urls["explicit"]: Manifest.parse_obj(
            {
                "extensions": [
                    {
                        "id": "lnurlp",
                        "name": "explicit name",
                        "short_description": "explicit description",
                        "icon": "https://example.com/explicit.png",
                        "version": versions["explicit"],
                        "archive": "https://example.com/explicit.zip",
                        "hash": "explicit-hash",
                    }
                ]
            }
        ),
        manifest_urls["github"]: Manifest.parse_obj(
            {
                "repos": [
                    {"id": "lnurlp", "organisation": "example", "repository": "lnurlp"}
                ]
            }
        ),
    }
    mocker.patch.object(
        InstallableExtension,
        "fetch_manifest",
        mocker.AsyncMock(side_effect=lambda url: manifests[url]),
    )
    mocker.patch.object(
        InstallableExtension,
        "from_github_release",
        mocker.AsyncMock(
            return_value=InstallableExtension(
                id="lnurlp",
                name="github name",
                short_description="github description",
                icon="https://example.com/github.png",
                version=versions["github"],
                meta=ExtensionMeta(
                    latest_release=ExtensionRelease(
                        name="GitHub release title",
                        description="Release notes, not the extension description",
                        version=versions["github"],
                        archive="https://example.com/github.zip",
                        source_repo="example/lnurlp",
                        is_github_release=True,
                    )
                ),
            )
        ),
    )

    extensions = await InstallableExtension._get_installable_extensions()

    assert len(extensions) == 1
    extension = extensions[0]
    assert extension.meta
    assert extension.meta.latest_release
    assert extension.meta.latest_release.version == "1.3.2"
    assert extension.name == f"{latest_source} name"
    assert extension.short_description == f"{latest_source} description"
    assert extension.icon == f"https://example.com/{latest_source}.png"


@pytest.mark.parametrize("with_candidate", [False, True])
def test_check_release_updates_display_is_optional(with_candidate: bool):
    extension = InstallableExtension(
        id="lnurlp",
        name="Old name",
        version="1.0.0",
        short_description="Old description",
        icon="https://example.com/old.png",
        meta=ExtensionMeta(has_free_release=True),
    )
    candidate = InstallableExtension(id="lnurlp", name="New name", version="1.3.2")
    release = ExtensionRelease(
        name="Release title",
        version="1.3.2",
        archive="https://example.com/latest.zip",
        source_repo="example/lnurlp",
        pay_link="https://example.com/pay",
    )

    if with_candidate:
        extension.check_release_updates(release, candidate=candidate)
    else:
        extension.check_release_updates(release)

    assert extension.meta
    assert extension.meta.latest_release is release
    assert extension.meta.has_free_release is True
    assert extension.meta.has_paid_release is True
    assert extension.name == ("New name" if with_candidate else "Old name")
    assert extension.short_description == (
        None if with_candidate else "Old description"
    )
    assert extension.icon == (None if with_candidate else "https://example.com/old.png")


@pytest.mark.parametrize("missing_release", [False, True])
def test_check_release_updates_ignores_unusable_candidate(missing_release: bool):
    extension = InstallableExtension(id="lnurlp", name="Old name", version="1.0.0")
    candidate = InstallableExtension(id="lnurlp", name="New name", version="2.0.0")
    release = (
        None
        if missing_release
        else ExtensionRelease(
            name="Release title",
            version="2.0.0",
            archive="https://example.com/future.zip",
            source_repo="example/lnurlp",
            is_version_compatible=False,
            pay_link="https://example.com/pay",
        )
    )
    before = extension.dict()

    extension.check_release_updates(release, candidate=candidate)

    assert extension.dict() == before


@pytest.mark.anyio
async def test_download_archive_follows_public_redirect(
    safe_http_mock, tmp_path, settings: Settings
):
    settings.lnbits_max_extension_archive_size_mb = 2
    resolver, handler = safe_http_mock
    content = b"x" * (2 * 1024 * 1024)
    handler.side_effect = [
        httpx.Response(302, headers={"Location": "https://cdn.example/demo.zip"}),
        httpx.Response(200, stream=httpx.ByteStream(content)),
    ]
    extension = make_installable_extension("demo")
    assert extension.meta and extension.meta.installed_release
    extension.meta.installed_release.hash = hashlib.sha256(content).hexdigest()
    archive = tmp_path / "demo.zip"

    await extension.download_archive(archive_path=archive)

    assert archive.read_bytes() == content
    assert [call.args[0] for call in resolver.await_args_list] == [
        "example.com",
        "cdn.example",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("redirect", [False, True])
async def test_download_archive_rejects_private_destination(
    safe_http_mock, tmp_path, redirect
):
    resolver, handler = safe_http_mock
    private = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    resolver.side_effect = [resolver.return_value, private] if redirect else [private]
    handler.side_effect = [
        httpx.Response(302, headers={"Location": "https://cdn.example/demo.zip"})
    ]
    archive = tmp_path / "demo.zip"
    archive.write_bytes(b"cached archive")

    with pytest.raises(
        ExtensionDownloadError, match="Cannot fetch extension archive"
    ) as error:
        await make_installable_extension("demo").download_archive(archive_path=archive)

    assert isinstance(error.value.__cause__, UnsafeHttpDestinationError)
    assert handler.call_count == (1 if redirect else 0)
    assert archive.read_bytes() == b"cached archive"


@pytest.mark.anyio
async def test_release_details_loads_public_description(safe_http_mock, settings):
    settings.lnbits_callback_url_rules = [r"https://webhooks\.example"]
    _, handler = safe_http_mock
    handler.side_effect = [
        httpx.Response(
            200,
            json={
                "name": "Demo",
                "description_md": "https://extensions.example/README.md",
            },
        ),
        httpx.Response(200, text="# Demo"),
    ]

    details = await ExtensionRelease.fetch_release_details(
        "https://extensions.example/config.json"
    )

    assert details == {"name": "Demo", "description_md": "# Demo"}
    assert handler.call_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["details", "description"])
@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1"])
async def test_release_details_rejects_private_destinations(
    safe_http_mock, settings, target, address
):
    settings.lnbits_callback_allow_private_ips = True
    resolver, handler = safe_http_mock
    private_address = [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (address, 443),
        )
    ]
    resolver.side_effect = (
        [resolver.return_value, private_address]
        if target == "description"
        else [private_address]
    )
    handler.side_effect = lambda request: httpx.Response(
        200, json={"description_md": "https://extensions.example/README.md"}
    )

    details = await ExtensionRelease.fetch_release_details(
        "https://extensions.example/config.json"
    )

    assert details is None
    assert handler.call_count == (1 if target == "description" else 0)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        "https://api.github.com/repos/example/extension",
        "https://raw.githubusercontent.com/example/extension/main/config.json",
    ],
)
async def test_release_config_sends_token_only_to_trusted_github_origins(
    settings: Settings, safe_http_mock, url: str
):
    settings.lnbits_ext_github_token = "github-secret"
    _, handler = safe_http_mock
    handler.side_effect = [httpx.Response(200, json=_extension_config_payload())]

    await ExtensionConfig.fetch_release_config(url)

    handler.assert_called_once()
    request = handler.call_args.args[0]
    assert request.headers["Host"] == httpx.URL(url).host
    assert request.headers["Authorization"] == "Bearer github-secret"
    assert request.headers["User-Agent"] == settings.user_agent


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        "https://extensions.example/config.json",
        "https://api.github.com.evil.example/config.json",
        "https://api.github.com./config.json",
        "https://raw.githubusercontent.com.evil.example/config.json",
        "http://api.github.com/config.json",
        "https://api.github.com:444/config.json",
    ],
)
async def test_release_config_does_not_send_token_to_untrusted_origins(
    settings: Settings, safe_http_mock, url: str
):
    settings.lnbits_ext_github_token = "github-secret"
    _, handler = safe_http_mock
    handler.side_effect = [httpx.Response(200, json=_extension_config_payload())]

    await ExtensionConfig.fetch_release_config(url)

    handler.assert_called_once()
    assert "Authorization" not in handler.call_args.args[0].headers


@pytest.mark.anyio
async def test_manifest_does_not_send_token_to_untrusted_origin(
    settings: Settings, safe_http_mock
):
    url = "https://extensions.example/manifest.json"
    settings.lnbits_ext_github_token = "github-secret"
    _, handler = safe_http_mock

    await InstallableExtension.fetch_manifest(url)

    handler.assert_called_once()
    assert "Authorization" not in handler.call_args.args[0].headers


@pytest.mark.anyio
@pytest.mark.parametrize("host", ["extensions.example", "raw.githubusercontent.com"])
async def test_manifest_rejects_private_addresses(safe_http_mock, host):
    resolver, handler = safe_http_mock
    resolver.return_value = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))
    ]

    with pytest.raises(ValueError, match="public addresses"):
        await InstallableExtension.fetch_manifest(f"https://{host}/manifest.json")

    handler.assert_not_called()


@pytest.mark.anyio
async def test_payment_info_rejects_private_addresses(safe_http_mock):
    resolver, handler = safe_http_mock
    resolver.return_value = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))
    ]
    release = make_extension_release("demo")

    assert await release.fetch_release_payment_info(100) is None
    resolver.assert_awaited_once()
    handler.assert_not_called()


@pytest.mark.anyio
async def test_metadata_and_payment_info_reject_oversized_json(safe_http_mock):
    _, handler = safe_http_mock
    # Both bodies are valid JSON so a parsing failure cannot hide a missing size check.
    padding = b" " * (1024 * 1024)
    handler.side_effect = [
        httpx.Response(200, content=b"{}" + padding),
        httpx.Response(200, content=b'{"amount": 100}' + padding),
    ]

    with pytest.raises(ValueError, match="HTTP response is too large"):
        await InstallableExtension.fetch_manifest(
            "https://extensions.example/manifest.json"
        )
    assert await make_extension_release("demo").fetch_release_payment_info() is None
    assert handler.call_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("host", ["extensions.example", "api.github.com"])
async def test_metadata_does_not_follow_redirects(safe_http_mock, settings, host):
    settings.lnbits_ext_github_token = "github-secret"
    _, handler = safe_http_mock
    handler.side_effect = [
        httpx.Response(
            302, headers={"Location": "https://extensions.example/config.json"}
        )
    ]

    with pytest.raises(httpx.HTTPStatusError):
        await ExtensionConfig.fetch_release_config(f"https://{host}/config.json")

    handler.assert_called_once()


@pytest.mark.anyio
async def test_release_config_rejects_url_credentials(
    settings: Settings,
    mocker: MockerFixture,
):
    settings.lnbits_ext_github_token = "github-secret"
    client_factory = mocker.patch("lnbits.core.models.extensions.SafeHttpClient")

    with pytest.raises(ValueError, match="must not contain credentials"):
        await ExtensionConfig.fetch_release_config(
            "https://github-secret@api.github.com/config.json"
        )

    client_factory.assert_not_called()


@pytest.mark.anyio
async def test_github_api_get_rejects_untrusted_origin(
    settings: Settings,
    mocker: MockerFixture,
):
    settings.lnbits_ext_github_token = "github-secret"
    client_factory = mocker.patch("lnbits.core.models.extensions.SafeHttpClient")

    with pytest.raises(ValueError, match="untrusted origin"):
        await github_api_get("https://api.github.com.evil.example/", "Cannot fetch")

    client_factory.assert_not_called()


@pytest.mark.anyio
async def test_github_repo_manifest_entry_accepts_integer_star_count(
    mocker: MockerFixture,
):
    # The GitHub API returns stargazers_count as a number. Declaring the field
    # as str made Pydantic 2 reject it and silently dropped every extension
    # listed through a "repos" manifest.
    async def fake_github_api_get(url: str, error_msg: str | None):
        if url.endswith("/releases/latest"):
            return {
                "name": "v1.0.0",
                "tag_name": "v1.0.0",
                "zipball_url": "https://api.github.com/repos/org/ext/zipball/v1.0.0",
                "html_url": "https://github.com/org/ext/releases/tag/v1.0.0",
            }
        if url.endswith("/config.json"):
            return _extension_config_payload()
        return {
            "stargazers_count": 42,
            "html_url": "https://github.com/org/ext",
            "default_branch": "main",
        }

    mocker.patch(
        "lnbits.core.models.extensions.github_api_get",
        side_effect=fake_github_api_get,
    )

    repo, release, _ = await InstallableExtension.fetch_github_repo_info("org", "ext")
    assert repo.stargazers_count == 42
    assert release.tag_name == "v1.0.0"

    ext = await InstallableExtension.from_github_release(
        GitHubRelease(id="ext", organisation="org", repository="ext")
    )
    assert ext is not None
    assert ext.stars == 42
    assert ext.version == "v1.0.0"
