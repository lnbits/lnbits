import re
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from ..wasm.config import WasmAPIRouteConfig
from .download import wasm_download_response

# Extensions share the LNbits origin. Keep cookies, active content, and transport
# headers under host control.
_ALLOWED_HEADERS = {
    "access-control-allow-headers",
    "access-control-allow-methods",
    "access-control-allow-origin",
    "access-control-expose-headers",
    "access-control-max-age",
    "allow",
    "cache-control",
    "content-language",
    "content-type",
    "etag",
    "expires",
    "last-modified",
    "retry-after",
    "vary",
}
_MEDIA_TYPE = re.compile(
    r"(text/plain|application/(?:json|[a-z0-9][a-z0-9.+-]*\+json))"
    r"(?:; *charset=utf-8)?",
    re.IGNORECASE | re.ASCII,
)


async def wasm_api_response(
    extension_id: str,
    route: WasmAPIRouteConfig,
    result: dict[str, Any],
    limits: dict[str, int],
) -> dict[str, Any] | Response:
    if route.response_mode == "json":
        return result
    if "download" in result:
        return await wasm_download_response(
            extension_id, result, limits["wasm_runtime_max_response_bytes"]
        )
    return wasm_http_response(result)


def wasm_http_response(result: dict[str, Any]) -> Response:
    status = result.get("status")
    if not isinstance(status, int) or not 200 <= status <= 599:
        raise HTTPException(500, "Invalid WASM HTTP response status.")
    headers = _response_headers(result.get("headers", {}))
    media_type = headers.get("content-type", "application/json")
    match = _MEDIA_TYPE.fullmatch(media_type)
    if not match:
        raise HTTPException(500, "Unsupported WASM HTTP response content type.")

    body = result.get("body")
    if status in {204, 205, 304} and body is not None:
        raise HTTPException(500, "This HTTP status requires an empty body.")
    if "body" not in result or status in {204, 205, 304}:
        return Response(status_code=status, headers=headers)
    if match[1].lower() == "text/plain":
        if not isinstance(body, str):
            raise HTTPException(500, "WASM text responses require a string body.")
        return PlainTextResponse(body, status_code=status, headers=headers)
    return JSONResponse(body, status_code=status, headers=headers)


def _response_headers(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise HTTPException(500, "WASM HTTP response headers must be an object.")
    headers = {"x-content-type-options": "nosniff"}
    for name, field in value.items():
        key = name.lower()
        if key not in _ALLOWED_HEADERS or key in headers:
            raise HTTPException(500, "Unsupported or duplicate WASM response header.")
        if not isinstance(field, str) or not re.fullmatch(r"[ -~]*", field):
            raise HTTPException(500, "Invalid WASM response header value.")
        headers[key] = field.strip()
    return headers
