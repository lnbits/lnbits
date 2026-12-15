import socket

import httpx
import pytest

from lnbits.core.models.extensions import ExtensionPermission
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.models import HttpRequest
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.client import http as wasm_http


def test_wasm_http_origin_normalization_and_url_rejections():
    assert (
        wasm_http._request_origin("https://EXAMPLE.com/path") == "https://example.com"
    )
    assert (
        wasm_http._request_origin("https://example.com:8443/path")
        == "https://example.com:8443"
    )
    assert (
        wasm_http._request_origin("https://[2001:db8::1]:8443/path")
        == "https://[2001:db8::1]:8443"
    )

    for url, message in [
        ("http://example.com", "https URLs"),
        ("https://user:pass@example.com", "credentials"),
        ("https:///missing-host", "hostname"),
        ("https://example.com:bad", "invalid port"),
    ]:
        with pytest.raises(PermissionError, match=message):
            wasm_http._request_origin(url)


@pytest.mark.anyio
async def test_allow_any_https_only_bypasses_the_origin_list(safe_http_mock):
    resolver, handler = safe_http_mock
    handler.side_effect = lambda request: httpx.Response(200, text="ok")
    saved = [{"host": "https://api.example.com"}]
    grant = ExtensionPermission(id="http.request", policies=saved, allow_any_https=True)
    request = HttpRequest(
        method="POST", url="https://other.example.com:8443/path", body="test"
    )
    for permission in (grant, grant.model_dump()):
        host = ExtensionHostAPI("demo", [permission], user_id="alice")
        assert (await host.http_request(request)).body == "ok"
        assert handler.call_args.args[0].url.port == 8443
    assert resolver.await_count == 2
    grant.allow_any_https = False
    limited = ExtensionHostAPI("demo", [grant], user_id="alice")
    with pytest.raises(PermissionError, match="not allowed"):
        await limited.http_request(request)
    assert resolver.await_count == 2
    await limited.http_request(HttpRequest(url=saved[0]["host"], body=None))
    assert handler.call_count == 3


@pytest.mark.anyio
async def test_allow_any_https_still_rejects_unsafe_urls_before_dns(safe_http_mock):
    resolver, handler = safe_http_mock
    for url in (
        "http://example.com",
        "https://user:pass@example.com/",
        "https://localhost/",
        "https://192.168.1.1",
        "https://[::1]",
        "https://example.com:0",
    ):
        with pytest.raises(PermissionError):
            await wasm_http.send_extension_http_request(
                "demoext", [], HttpRequest(url=url, body=None), allow_any_https=True
            )
    resolver.assert_not_awaited()
    handler.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("allow_any", [False, True])
@pytest.mark.parametrize(
    "target_ip",
    ["127.0.0.1", "10.0.0.2", "64:ff9b::127.0.0.1", "64:ff9b::a9fe:a9fe", "8.8.8.8"],
)
async def test_wasm_http_rejects_internal_and_self_hosts(
    safe_http_mock, settings, target_ip, allow_any
):
    resolver, handler = safe_http_mock
    settings.lnbits_callback_allow_private_ips = True
    settings.lnbits_outbound_host_ips = ["8.8.8.8"]
    resolver.return_value = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (target_ip, 443))
    ]
    for url in (
        "https://api.example.com",
        str(httpx.URL("https://example.com").copy_with(host=target_ip)),
    ):
        with pytest.raises(PermissionError, match="target is not allowed"):
            await wasm_http.send_extension_http_request(
                "demoext",
                [url],
                HttpRequest(url=url, body=None),
                allow_any_https=allow_any,
            )
    handler.assert_not_called()


@pytest.mark.anyio
async def test_wasm_http_rejects_self_hostname_before_dns(safe_http_mock, settings):
    resolver, handler = safe_http_mock
    settings.lnbits_baseurl = "https://api.example.com"
    with pytest.raises(PermissionError, match="target is not allowed"):
        await wasm_http.send_extension_http_request(
            "demoext",
            ["https://api.example.com"],
            HttpRequest(url="https://api.example.com", body=None),
        )
    resolver.assert_not_awaited()
    handler.assert_not_called()


def test_wasm_http_strips_forbidden_headers_and_normalizes_timeout():
    assert wasm_http._request_headers(
        {
            " Host ": "evil.example",
            "Content-Length": "10",
            "X-Trace": "ok",
            "Cookie": "session=secret",
        }
    ) == {"X-Trace": "ok"}
    assert wasm_http._response_headers(
        {
            "content-length": "10",
            "set-cookie": "session=secret",
            "x-safe": "ok",
        }
    ) == {"x-safe": "ok"}
    assert wasm_http._timeout_seconds(None, 10.0) == 10.0
    assert wasm_http._timeout_seconds(2500, 10.0) == 2.5
    assert wasm_http._timeout_seconds(0, 10.0) is None


@pytest.mark.anyio
async def test_wasm_http_request_enforces_policies_and_pins_dns(
    safe_http_mock, settings
):
    resolver, handler = safe_http_mock
    settings.lnbits_callback_url_rules = [r"https://webhooks\.example"]

    def respond(request):
        # A later resolution would reach loopback, but the request is already pinned.
        resolver.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
        ]
        return httpx.Response(
            201,
            headers={
                "content-type": "application/json",
                "set-cookie": "session=secret",
            },
            content=b'{"ok":true}',
        )

    handler.side_effect = respond
    response = await wasm_http.send_extension_http_request(
        "demoext",
        [{"host": "https://api.example.com"}],
        HttpRequest(
            method="POST",
            url="https://api.example.com/path",
            headers={"Host": "evil.example", "Cookie": "secret", "X-Test": "yes"},
            body="{}",
        ),
        timeout_ms=500,
        max_response_bytes=100,
    )
    assert response.status_code == 201
    assert response.body == '{"ok":true}'
    assert response.headers == {"content-type": "application/json"}
    resolver.assert_awaited_once()
    request = handler.call_args.args[0]
    assert str(request.url) == "https://93.184.216.34/path"
    assert request.headers["host"] == "api.example.com"
    assert request.headers["x-test"] == "yes"
    assert "cookie" not in request.headers
    assert request.content == b"{}"
    assert request.extensions["sni_hostname"] == "api.example.com"
    assert request.extensions["timeout"]["read"] == 0.5

    with pytest.raises(PermissionError, match="not allowed"):
        await wasm_http.send_extension_http_request(
            "demoext",
            [{"host": "https://api.example.com"}],
            HttpRequest(url="https://other.example.com/path", body=None),
        )
    with pytest.raises(PermissionError, match="non-empty hosts"):
        await wasm_http.send_extension_http_request(
            "demoext", [], HttpRequest(url="https://api.example.com/path", body=None)
        )
    resolver.assert_awaited_once()
    handler.assert_called_once()


@pytest.mark.anyio
async def test_wasm_http_base64_preserves_bytes_and_limits(safe_http_mock):
    _, handler = safe_http_mock
    origin = "https://api.example.com"
    grant = ExtensionPermission(id="http.request", policies=[{"host": origin}])
    host = ExtensionAPIHost(
        ExtensionHostAPI(
            "demo",
            [grant],
            user_id="alice",
            runtime_limits={"wasm_runtime_max_http_response_bytes": 4},
        )
    )
    payload = {"url": f"{origin}/file", "response-encoding": "base64"}
    with pytest.raises(PermissionError, match="not allowed"):
        await host.invoke(
            "http-request", {**payload, "url": "https://other.example.com"}
        )
    handler.assert_not_called()

    handler.side_effect = lambda request: httpx.Response(
        200,
        headers={"content-type": "application/octet-stream", "set-cookie": "private"},
        content=b"\xfb\xff\x00\x80",
    )
    result = await host.invoke("http-request", payload)
    assert result == {
        "statusCode": 200,
        "headers": [("content-type", "application/octet-stream")],
        "body": "+/8AgA==",
    }

    handler.side_effect = lambda request: httpx.Response(200, content=b"12345")
    with pytest.raises(ValueError, match="response is too large"):
        await host.invoke("http-request", payload)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "options", [{}, {"response_encoding": None}, {"response_encoding": "text"}]
)
async def test_wasm_http_text_preserves_response_charset(safe_http_mock, options):
    _, handler = safe_http_mock
    handler.side_effect = lambda request: httpx.Response(
        200,
        headers={"content-type": "text/plain; charset=iso-8859-1"},
        content=b"caf\xe9",
    )
    origin = "https://api.example.com"
    result = await wasm_http.send_extension_http_request(
        "demo", [origin], HttpRequest(url=origin, **options)
    )
    assert result.body == "café"


def test_wasm_http_rejects_unknown_response_encoding():
    with pytest.raises(ValueError, match="response_encoding"):
        HttpRequest.model_validate(
            {"url": "https://api.example.com", "response_encoding": "hex"}
        )


@pytest.mark.anyio
async def test_wasm_http_request_rejects_oversized_bodies_and_responses(safe_http_mock):
    resolver, handler = safe_http_mock
    with pytest.raises(ValueError, match="body is too large"):
        await wasm_http.send_extension_http_request(
            "demoext",
            [{"host": "https://api.example.com"}],
            HttpRequest.model_construct(
                method="GET",
                url="https://api.example.com/path",
                headers={},
                body="x" * 65_537,
            ),
        )
    resolver.assert_not_awaited()
    handler.assert_not_called()
    handler.side_effect = lambda request: httpx.Response(200, content=b"123456789")
    with pytest.raises(ValueError, match="response is too large"):
        await wasm_http.send_extension_http_request(
            "demoext",
            ["https://api.example.com"],
            HttpRequest(url="https://api.example.com", body=None),
            max_response_bytes=8,
        )
    handler.side_effect = lambda request: httpx.Response(
        200, content=b"x" * (wasm_http.HTTP_MAX_RESPONSE_BYTES + 1)
    )
    with pytest.raises(ValueError, match="response is too large"):
        await wasm_http.send_extension_http_request(
            "demoext",
            ["https://api.example.com"],
            HttpRequest(url="https://api.example.com", body=None),
        )


@pytest.mark.anyio
@pytest.mark.parametrize("allow_any", [False, True])
async def test_wasm_http_preserves_disabled_limits_and_does_not_follow_redirects(
    safe_http_mock, allow_any
):
    _, handler = safe_http_mock
    body = b"x" * 1048577
    handler.side_effect = lambda request: httpx.Response(200, content=body)
    response = await wasm_http.send_extension_http_request(
        "demoext",
        ["https://api.example.com"],
        HttpRequest(url="https://api.example.com", body=None),
        timeout_ms=0,
        max_response_bytes=0,
    )
    assert response.body == body.decode()
    assert handler.call_args.args[0].extensions["timeout"]["read"] is None
    handler.reset_mock()
    handler.side_effect = lambda request: httpx.Response(
        302, headers={"location": "https://other.example.com"}
    )
    response = await wasm_http.send_extension_http_request(
        "demoext",
        [] if allow_any else ["https://api.example.com"],
        HttpRequest(url="https://api.example.com", body=None),
        allow_any_https=allow_any,
    )
    assert response.status_code == 302
    handler.assert_called_once()


@pytest.mark.anyio
async def test_wasm_http_request_hides_transport_errors(safe_http_mock):
    _, handler = safe_http_mock
    handler.side_effect = httpx.ConnectError("sensitive transport detail")
    with pytest.raises(ValueError, match=r"^HTTP request failed\.$"):
        await wasm_http.send_extension_http_request(
            "demoext",
            [{"host": "https://api.example.com"}],
            HttpRequest(url="https://api.example.com/path", body=None),
        )
