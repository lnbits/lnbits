from __future__ import annotations

import base64
from typing import Any
from urllib.parse import urlsplit

import httpx

from lnbits.helpers import is_public_host
from lnbits.utils.safe_http import SafeHttpClient, UnsafeHttpDestinationError

from ..api.models import HttpRequest, HttpResponse

HTTP_REQUEST_TIMEOUT_SECONDS = 10.0
HTTP_MAX_RESPONSE_BYTES = 262_144

_FORBIDDEN_REQUEST_HEADERS = {
    "connection",
    "content-length",
    "cookie",
    "host",
    "proxy-authorization",
    "transfer-encoding",
}
_FORBIDDEN_RESPONSE_HEADERS = {
    "connection",
    "content-length",
    "set-cookie",
    "transfer-encoding",
}


async def send_extension_http_request(
    extension_id: str,
    policies: list[Any],
    request: HttpRequest,
    *,
    allow_any_https: bool = False,
    timeout_ms: int | None = None,
    max_response_bytes: int | None = None,
) -> HttpResponse:
    origin = _request_origin(request.url, require_public=allow_any_https)
    if not allow_any_https and origin not in _allowed_origins(policies):
        raise PermissionError(
            f"Extension '{extension_id}' is not allowed to request '{origin}'."
        )

    headers = _request_headers(request.headers)
    body = request.body.encode() if request.body is not None else b""
    if len(body) > 65_536:
        raise ValueError("HTTP request body is too large.")

    try:
        async with SafeHttpClient(
            timeout=_timeout_seconds(timeout_ms, HTTP_REQUEST_TIMEOUT_SECONDS),
            apply_callback_rules=False,
        ) as client:
            async with client.stream(
                request.method,
                request.url,
                headers=headers,
                content=body,
            ) as response:
                raw_body = await _read_limited_response(
                    response,
                    max_response_bytes=max_response_bytes,
                )
                return HttpResponse(
                    status_code=response.status_code,
                    headers=_response_headers(dict(response.headers)),
                    body=(
                        base64.b64encode(raw_body).decode("ascii")
                        if request.response_encoding == "base64"
                        else raw_body.decode(response.encoding or "utf-8", "replace")
                    ),
                )
    except (UnsafeHttpDestinationError, httpx.InvalidURL) as exc:
        raise PermissionError("HTTP request target is not allowed.") from exc
    except httpx.RequestError as exc:
        raise ValueError("HTTP request failed.") from exc


def _allowed_origins(policies: list[Any]) -> set[str]:
    if not isinstance(policies, list) or not policies:
        raise PermissionError("HTTP requests require a non-empty hosts policy.")

    origins: set[str] = set()
    for policy in policies:
        host = policy.get("host") if isinstance(policy, dict) else policy
        if not isinstance(host, str) or not host:
            continue
        origins.add(_request_origin(host))
    if not origins:
        raise PermissionError("HTTP requests require at least one valid host.")
    return origins


def _request_origin(
    url: str, *, origin_only: bool = False, require_public: bool = False
) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise PermissionError("HTTP requests require https URLs.")
    if parsed.username is not None or parsed.password is not None:
        raise PermissionError("HTTP requests cannot include credentials in URLs.")
    if not parsed.hostname:
        raise PermissionError("HTTP requests require a hostname.")

    hostname = parsed.hostname.lower()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    port = _url_port(parsed)
    if (origin_only or require_public) and (
        port == 0 or "%" in hostname or not is_public_host(parsed.hostname)
    ):
        raise PermissionError("HTTP request target is not allowed.")
    if origin_only:
        # Compare with the raw input so even empty query/fragment delimiters
        # and characters stripped by urlsplit cannot be silently discarded.
        authority = hostname if port is None else f"{hostname}:{port}"
        if url.lower().removesuffix("/") != f"https://{authority}":
            raise PermissionError("Expected a public HTTPS origin.")
    if port is None or port == 443:
        return f"https://{hostname}"
    return f"https://{hostname}:{port}"


def _url_port(parsed: Any) -> int | None:
    try:
        return parsed.port
    except ValueError as exc:
        raise PermissionError("HTTP request URL has an invalid port.") from exc


def _request_headers(headers: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for key, value in headers.items():
        header = key.strip()
        if not header:
            continue
        if header.lower() in _FORBIDDEN_REQUEST_HEADERS:
            continue
        clean[header] = value
    return clean


async def _read_limited_response(
    response: httpx.Response,
    *,
    max_response_bytes: int | None = None,
) -> bytes:
    limit = (
        HTTP_MAX_RESPONSE_BYTES if max_response_bytes is None else max_response_bytes
    )
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if limit > 0 and size > limit:
            raise ValueError("HTTP response is too large.")
        chunks.append(chunk)
    return b"".join(chunks)


def _timeout_seconds(timeout_ms: int | None, default: float) -> float | None:
    if timeout_ms is None:
        return default
    if timeout_ms <= 0:
        return None
    return timeout_ms / 1000


def _response_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in _FORBIDDEN_RESPONSE_HEADERS
    }
