import hashlib

import httpx
import jwt
import pytest
from fastapi import APIRouter, FastAPI

from lnbits.helpers import (
    check_callback_url,
    create_access_token,
    decrypt_internal_message,
    download_url,
    download_url_async,
    encrypt_internal_message,
    file_hash,
    filter_dict_keys,
    get_api_routes,
    get_db_vendor_name,
    is_lnbits_version_ok,
    is_valid_email_address,
    is_valid_external_id,
    is_valid_label,
    is_valid_pubkey,
    is_valid_username,
    normalize_endpoint,
    normalize_path,
    path_segments,
    sha256s,
    static_url_for,
    url_for,
    version_parse,
)
from lnbits.settings import ASSET_CACHE_KEY, Settings


@pytest.mark.anyio
def test_check_callback_url_not_allowed(settings: Settings):
    settings.lnbits_callback_url_rules = [
        "https?://([a-zA-Z0-9.-]+\\.[a-zA-Z]{2,})(:\\d+)?"
    ]
    with pytest.raises(ValueError, match="Callback URL is not allowed"):
        check_callback_url("xx")

    with pytest.raises(
        ValueError,
        match="Callback URL origin 'http://localhost:3000' is not allowed",
    ):
        check_callback_url("http://localhost:3000/callback")

    with pytest.raises(
        ValueError,
        match="Callback URL origin 'https://localhost:3000' is not allowed",
    ):
        check_callback_url("https://localhost:3000/callback")

    with pytest.raises(
        ValueError,
        match="Callback URL origin 'http://192.168.2.2:3000' is not allowed",
    ):
        check_callback_url("http://192.168.2.2:3000/callback")

    with pytest.raises(ValueError, match="Callback URL is not allowed"):
        check_callback_url("http://ok.example.com@169.254.169.254/latest/meta-data/")


@pytest.mark.anyio
def test_check_callback_url_no_rules(settings: Settings):
    settings.lnbits_callback_url_rules = [
        "https?://([a-zA-Z0-9.-]+\\.[a-zA-Z]{2,})(:\\d+)?"
    ]
    settings.lnbits_callback_url_rules.append(".*")
    check_callback_url("http://localhost/callback")


@pytest.mark.anyio
def test_check_callback_url_allow_all(settings: Settings):
    settings.lnbits_callback_url_rules = []
    check_callback_url("http://localhost/callback")
    with pytest.raises(ValueError, match="Callback URL is not allowed"):
        check_callback_url("xyz")


@pytest.mark.anyio
def test_check_callback_url_allowed(settings: Settings):
    settings.lnbits_callback_url_rules = [
        "https?://([a-zA-Z0-9.-]+\\.[a-zA-Z]{2,})(:\\d+)?"
    ]
    check_callback_url("http://google.com/callback")
    check_callback_url("http://google.com:80/callback")
    check_callback_url("http://google.com:8080/callback")
    check_callback_url("https://google.com/callback")
    check_callback_url("https://google.com:443/callback")


@pytest.mark.anyio
def test_check_callback_url_multiple_rules(settings: Settings):
    with pytest.raises(
        ValueError,
        match="Callback URL origin 'http://localhost:3000' is not allowed",
    ):
        check_callback_url("http://localhost:3000/callback")

    settings.lnbits_callback_url_rules.append("http://localhost:3000")
    check_callback_url("http://localhost:3000/callback")  # should not raise

    with pytest.raises(
        ValueError,
        match="Callback URL origin 'https://localhost:3000' is not allowed",
    ):
        check_callback_url("https://localhost:3000/callback")

    settings.lnbits_callback_url_rules.append("https://localhost:3000")
    check_callback_url("https://localhost:3000/callback")  # should not raise


def test_get_db_vendor_name(settings: Settings):
    original_database_url = settings.lnbits_database_url
    try:
        settings.lnbits_database_url = None
        assert get_db_vendor_name() == "SQLite"

        settings.lnbits_database_url = "postgres://localhost/db"
        assert get_db_vendor_name() == "PostgreSQL"

        settings.lnbits_database_url = "cockroachdb://localhost/db"
        assert get_db_vendor_name() == "CockroachDB"
    finally:
        settings.lnbits_database_url = original_database_url


def test_url_helpers(settings: Settings):
    assert url_for("/api/v1/wallet", external=False, usr="user") == (
        "/api/v1/wallet?usr=user&"
    )
    assert url_for("/api/v1/wallet", external=True, usr="user") == (
        f"http://{settings.host}:{settings.port}/api/v1/wallet?usr=user&"
    )
    assert static_url_for("static", "bundle.min.js") == (
        f"/static/bundle.min.js?v={ASSET_CACHE_KEY}"
    )


@pytest.mark.parametrize(
    ("value", "validator"),
    [
        ("alice@example.com", is_valid_email_address),
        ("alice_1", is_valid_username),
        ("Label 1", is_valid_label),
        ("external-id-1", is_valid_external_id),
        ("a" * 64, is_valid_pubkey),
    ],
)
def test_validation_helpers_valid(value, validator):
    assert validator(value) is True


@pytest.mark.parametrize(
    ("value", "validator"),
    [
        ("alice@example", is_valid_email_address),
        ("_alice", is_valid_username),
        ("alice\n", is_valid_username),
        ("bad/label", is_valid_label),
        ("contains spaces", is_valid_external_id),
        ("xyz", is_valid_pubkey),
        ("g" * 64, is_valid_pubkey),
        ("0x" + "a" * 62, is_valid_pubkey),
        (" " + "a" * 63, is_valid_pubkey),
        ("a" * 63 + "\n", is_valid_pubkey),
        ("a_" * 31 + "aa", is_valid_pubkey),
    ],
)
def test_validation_helpers_invalid(value, validator):
    assert validator(value) is False


def test_is_valid_external_id_rejects_long_and_multiline_values():
    assert is_valid_external_id("x" * 257) is False
    assert is_valid_external_id("evil\nnewline") is False


def test_access_token_and_internal_message_helpers(settings: Settings):
    token = create_access_token(
        {"sub": "alice", "usr": None, "email": "alice@example.com"},
        token_expire_minutes=1,
    )
    payload = jwt.decode(token, settings.auth_secret_key, ["HS256"])
    assert payload["sub"] == "alice"
    assert payload["email"] == "alice@example.com"
    assert "usr" not in payload
    assert "exp" in payload

    assert encrypt_internal_message(None) is None
    assert decrypt_internal_message(None) is None

    encrypted = encrypt_internal_message("secret-message", urlsafe=True)
    assert encrypted is not None
    assert decrypt_internal_message(encrypted, urlsafe=True) == "secret-message"


def test_filter_dict_keys_returns_copy_when_no_filters():
    original = {"a": 1, "b": 2}

    clone = filter_dict_keys(original, None)
    filtered = filter_dict_keys(original, ["b", "missing"])

    assert clone == original
    assert clone is not original
    assert filtered == {"b": 2}


def test_version_helpers(settings: Settings):
    original_version = settings.version
    try:
        settings.version = "1.2.3"
        assert version_parse("1.2.3rc4") == version_parse("1.2.3")
        assert version_parse("invalid-version") == version_parse("0.0.0")
        assert is_lnbits_version_ok("1.2.0", "2.0.0") is True
        assert is_lnbits_version_ok("2.0.0", None) is False
        assert is_lnbits_version_ok(None, "1.2.3") is False
    finally:
        settings.version = original_version


def test_download_url_rejects_non_http_schemes(tmp_path):
    with pytest.raises(ValueError, match="HTTP target is not allowed"):
        download_url("ftp://example.com", tmp_path / "download.bin")


@pytest.mark.anyio
async def test_download_url_accepts_exact_size_limit(
    tmp_path, safe_http_mock, mocker, settings: Settings
):
    settings.lnbits_max_extension_archive_size_mb = 1
    payload = b"x" * (1024 * 1024)
    _, handler = safe_http_mock
    response = httpx.Response(200, stream=httpx.ByteStream(payload))
    read = mocker.spy(response, "aiter_raw")
    handler.side_effect = [response]
    archive = tmp_path / "extension.zip"

    download_url("https://93.184.216.34/extension.zip", archive)

    assert archive.read_bytes() == payload
    read.assert_called_once_with(chunk_size=64 * 1024)


@pytest.mark.anyio
async def test_download_url_discards_incomplete_archive(tmp_path, safe_http_mock):
    async def incomplete_body():
        yield b"x" * (64 * 1024)
        raise httpx.RemoteProtocolError("Connection closed before the response ended")

    _, handler = safe_http_mock
    handler.side_effect = [httpx.Response(200, content=incomplete_body())]

    with pytest.raises(OSError, match="Incomplete extension archive"):
        await download_url_async(
            "https://example.com/extension.zip", tmp_path / "extension.zip"
        )

    assert list(tmp_path.iterdir()) == []


def test_file_hash(tmp_path):
    filename = tmp_path / "payload.txt"
    filename.write_text("hello world")

    assert file_hash(filename) == hashlib.sha256(b"hello world").hexdigest()


def test_get_api_routes_extracts_v1_paths():
    app = FastAPI()
    router = APIRouter(prefix="/myext")

    @app.get("/api/v1/payments")
    async def payments():
        return {}

    @router.get("/api/v1/settings")
    async def extension_settings():
        return {}

    @app.get("/health")
    async def health():
        return {}

    app.include_router(router)
    routes = get_api_routes([*app.routes, object()])

    assert routes == {
        "/api/v1/payments": "Payments",
        "/myext/api/v1": "Myext",
    }


def test_path_and_hash_helpers():
    assert path_segments("/wallet/path") == ["wallet", "path"]
    assert normalize_path(None) == "/"
    assert normalize_endpoint("example.com/") == "https://example.com"
    assert normalize_endpoint("ws://socket.example.com") == "ws://socket.example.com"
    assert (
        normalize_endpoint("http://example.com/", add_proto=False)
        == "http://example.com"
    )

    assert sha256s("hello") == hashlib.sha256(b"hello").hexdigest()
