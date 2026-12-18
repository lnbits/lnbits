from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import HTTPException

from lnbits.core.crud.extensions import (
    get_installed_extension,
    get_user_extension,
)
from lnbits.core.db import core_app_extra
from lnbits.core.models.extensions import InstallableExtension

from ..api.models import ExtensionApiRequest, HttpResponse

EXTENSION_API_TIMEOUT_SECONDS = 10.0
EXTENSION_API_MAX_RESPONSE_BYTES = 262_144

_READ_METHODS = {"GET"}
_WRITE_METHODS = {"DELETE", "PATCH", "POST", "PUT"}
_EXTENSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


async def send_extension_api_request(
    caller_extension_id: str,
    policies: list[Any],
    user_id: str | None,
    access_token: str | None,
    request: ExtensionApiRequest,
    *,
    timeout_ms: int | None = None,
    max_response_bytes: int | None = None,
) -> HttpResponse:
    if not user_id:
        raise PermissionError("Extension API requests require authentication.")
    if not access_token:
        raise PermissionError("Extension API requests require an account access token.")

    target_extension_id = _target_extension_id(request.extension_id)
    access = _target_extension_access(policies, target_extension_id)
    _require_method_access(caller_extension_id, target_extension_id, access, request)
    if target_extension_id == caller_extension_id:
        raise PermissionError("Extension API self-calls are prohibited.")

    path = _extension_api_path(request.path)
    body = (request.body or "").encode()
    if len(body) > 65_536:
        raise ValueError("Extension API request body is too large.")

    from ..routes.api import dispatch_wasm_api_request

    timeout = EXTENSION_API_TIMEOUT_SECONDS if timeout_ms is None else timeout_ms / 1000
    try:
        async with asyncio.timeout(timeout if timeout > 0 else None):
            caller = await _require_enabled_extension(caller_extension_id, user_id)
            # An admin may have narrowed the grant during this invocation.
            current = next(
                (
                    p.policies
                    for p in caller.permissions
                    if p.id == "extension.api.request"
                ),
                None,
            )
            _require_method_access(
                caller_extension_id,
                target_extension_id,
                _target_extension_access(current or [], target_extension_id),
                request,
            )
            await _require_enabled_extension(target_extension_id, user_id)
            response = await dispatch_wasm_api_request(
                target_extension_id, request.method, path, body, user_id, access_token
            )
    except TimeoutError:
        return HttpResponse(status_code=504)
    except HTTPException as exc:
        # Never forward host exception details or authentication challenges.
        return HttpResponse(status_code=exc.status_code)

    if 300 <= response.status_code < 400:
        raise PermissionError("Extension API redirects are prohibited.")
    limit = (
        EXTENSION_API_MAX_RESPONSE_BYTES
        if max_response_bytes is None
        else max_response_bytes
    )
    if limit > 0 and len(response.body) > limit:
        raise ValueError("Extension API response is too large.")
    media_type = response.headers.get("content-type", "").partition(";")[0].strip()
    if response.body and not re.fullmatch(
        r"text/[^/]+|application/(?:json|[a-z0-9.+-]+\+json)", media_type.lower()
    ):
        raise ValueError("Extension API responses must be text or JSON.")
    return HttpResponse(
        status_code=response.status_code,
        headers={k: v for k, v in response.headers.items() if k != "content-length"},
        body=bytes(response.body).decode("utf-8"),
    )


def _target_extension_id(extension_id: str) -> str:
    target = extension_id.strip()
    if not target or not _EXTENSION_ID_RE.match(target):
        raise PermissionError("Extension API request has an invalid target extension.")
    return target


def _target_extension_access(policies: list[Any], target_extension_id: str) -> set[str]:
    if not isinstance(policies, list) or not policies:
        raise PermissionError(
            "Extension API requests require a non-empty extensions policy."
        )

    for extension in policies:
        if isinstance(extension, str):
            extension_id = extension
            access = ["read"]
        elif isinstance(extension, dict):
            raw_extension_id = extension.get("id")
            raw_access = extension.get("access")
            if not isinstance(raw_extension_id, str):
                continue
            if not isinstance(raw_access, list):
                raise PermissionError(
                    f"Extension API target '{target_extension_id}' "
                    "has no access policy."
                )
            extension_id = raw_extension_id
            access = raw_access
        else:
            continue

        if extension_id != target_extension_id:
            continue
        clean_access = {
            item
            for item in access
            if isinstance(item, str) and item in {"read", "write"}
        }
        if clean_access:
            return clean_access
        break

    raise PermissionError(
        f"Extension API target '{target_extension_id}' is not allowed."
    )


def _require_method_access(
    caller_extension_id: str,
    target_extension_id: str,
    access: set[str],
    request: ExtensionApiRequest,
) -> None:
    if request.method in _READ_METHODS:
        required_access = "read"
    elif request.method in _WRITE_METHODS:
        required_access = "write"
    else:
        raise PermissionError("Extension API request method is not allowed.")

    if required_access not in access:
        raise PermissionError(
            f"Extension '{caller_extension_id}' cannot {required_access} "
            f"extension '{target_extension_id}'."
        )


async def _require_enabled_extension(ext_id: str, user_id: str) -> InstallableExtension:
    extension = await get_installed_extension(ext_id)
    if (
        not extension
        or not extension.active
        or not core_app_extra.wasm_extension_registry.get(ext_id)
    ):
        raise PermissionError("WASM extension is not installed or enabled.")
    entry = await get_user_extension(user_id, ext_id)
    if not entry or not entry.active or not entry.has_access:
        raise PermissionError("WASM extension is not active for this user.")
    return extension


def _extension_api_path(path: str) -> str:
    route = path.partition("?")[0]
    if (
        not re.fullmatch(r"/[A-Za-z0-9._~/-]*", route)
        or "//" in route
        or any(part in {".", ".."} for part in route.split("/"))
        or "#" in path
        or not path.isascii()
        or not path.isprintable()
    ):
        raise PermissionError("Invalid target-relative extension API path.")
    return path
