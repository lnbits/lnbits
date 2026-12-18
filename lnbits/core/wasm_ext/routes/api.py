from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.routing import compile_path
from starlette.types import Message

from lnbits.core.db import core_app_extra
from lnbits.core.models import Account
from lnbits.core.services.extensions import get_wasm_runtime_limits_for_extension
from lnbits.core.wasm_ext.storage.crud import storage_get_row_owner_id
from lnbits.decorators import check_access_token, check_account_exists
from lnbits.settings import settings

from ..wasm.config import WasmAPIRouteConfig
from ..wasm.invoke import invoke_wasm_extension_export
from ..wasm.loader import WasmExtension
from .manifest import ManifestSource, register_web_manifest_routes
from .open_api import wasm_extension_api_openapi_metadata, wasm_extension_api_tag
from .response import wasm_api_response
from .security import require_wasm_extension_admin

_WASM_EXTENSION_API_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


class WasmRequestBodyTooLargeError(ValueError):
    pass


@dataclass(frozen=True)
class WasmRoutePayload:
    data: dict[str, Any]
    request_bytes: int | None


@dataclass(frozen=True)
class WasmAPIRouteRegistration:
    route_config: WasmAPIRouteConfig
    method: str
    route_path: str
    export_name: str
    path_params: dict[str, str]
    auth: str
    route_name: str


def register_wasm_extension_api_routes(app: FastAPI, extension: WasmExtension) -> None:
    route_registrations = [
        _wasm_extension_api_route_registration(extension, route_config)
        for route_config in extension.config.api_routes
    ]

    openapi_schema_changed = _remove_wasm_extension_api_routes(app, extension.id)
    manifest_sources: dict[str, ManifestSource] = {}
    for route_registration in route_registrations:
        if _add_wasm_extension_api_route(
            app, extension, route_registration, manifest_sources
        ):
            openapi_schema_changed = True
    register_web_manifest_routes(app, extension.config, manifest_sources)
    if openapi_schema_changed:
        app.openapi_schema = None


def unregister_wasm_extension_api_routes(app: FastAPI, ext_id: str) -> bool:
    openapi_schema_changed = _remove_wasm_extension_api_routes(app, ext_id)
    if openapi_schema_changed:
        app.openapi_schema = None
    return openapi_schema_changed


async def dispatch_wasm_api_request(
    ext_id: str, method: str, path: str, body: bytes, user_id: str, access_token: str
) -> Response:
    """Match only the registered component's declared API, in declaration order."""
    extension = core_app_extra.wasm_extension_registry.get(ext_id)
    if not isinstance(extension, WasmExtension):
        raise PermissionError("Unknown WASM extension.")
    relative, _, query = path.partition("?")
    full_path = _wasm_extension_api_path(extension, relative)

    async def receive() -> Message:
        return {"type": "http.request", "body": body}

    for config in extension.config.api_routes:
        if config.method != method:
            continue
        route = _wasm_extension_api_route_registration(extension, config)
        pattern, _, converters = compile_path(route.route_path)
        match = pattern.match(full_path)
        if not match:
            continue
        params = {k: converters[k].convert(v) for k, v in match.groupdict().items()}
        request = Request(
            {
                "type": "http",
                "method": method,
                "path": full_path,
                "path_params": params,
                "query_string": query.encode(),
                "headers": [],
            },
            receive,
        )
        account = await check_account_exists(request, access_token)
        if account.id != user_id:
            raise PermissionError("Extension API account mismatch.")
        if route.auth == "admin":
            await require_wasm_extension_admin(ext_id)(account)
        # Preserve public/admin owner semantics. Never pass the token onward.
        result = await _invoke_wasm_api_request(
            extension,
            route,
            request,
            account if route.auth == "user" else None,
            nested=True,
        )
        return result if isinstance(result, Response) else JSONResponse(result)
    raise PermissionError("Undeclared WASM API route.")


def _add_wasm_extension_api_route(
    app: FastAPI,
    extension: WasmExtension,
    route_registration: WasmAPIRouteRegistration,
    manifest_sources: dict[str, ManifestSource],
) -> bool:
    method = route_registration.method
    route_path = route_registration.route_path
    auth = route_registration.auth
    route_name = route_registration.route_name
    route_config = route_registration.route_config
    http_response = route_config.response_mode == "http"
    openapi = wasm_extension_api_openapi_metadata(extension, route_config, method)

    if not _prepare_wasm_extension_api_route(app, route_path, method, route_name):
        return False

    async def invoke_private_wasm_extension_export(
        request: Request,
        access_token: Annotated[str | None, Depends(check_access_token)],
        account: Account = Depends(check_account_exists),
    ) -> dict[str, Any] | Response:
        return await _invoke_wasm_api_request(
            extension, route_registration, request, account, access_token
        )

    async def invoke_without_account_token(
        request: Request,
    ) -> dict[str, Any] | Response:
        return await _invoke_wasm_api_request(extension, route_registration, request)

    if method == "GET" and auth == "public":
        manifest_sources[route_config.path] = invoke_without_account_token

    app.add_api_route(
        route_path,
        (
            invoke_private_wasm_extension_export
            if auth == "user"
            else invoke_without_account_token
        ),
        methods=[method],
        response_class=Response if http_response else JSONResponse,
        response_model=None if http_response else dict[str, Any],
        dependencies=(
            [Depends(require_wasm_extension_admin(extension.id))]
            if auth == "admin"
            else []
        ),
        name=route_name,
        tags=[wasm_extension_api_tag(extension)],
        summary=openapi.summary,
        description=openapi.description,
        operation_id=openapi.operation_id,
        openapi_extra=openapi.openapi_extra,
        include_in_schema=True,
    )
    return True


async def _invoke_wasm_api_request(
    extension: WasmExtension,
    route: WasmAPIRouteRegistration,
    request: Request,
    account: Account | None = None,
    access_token: str | None = None,
    *,
    nested: bool = False,
) -> dict[str, Any] | Response:
    route_config = route.route_config
    path_params = route.path_params
    export_name = route.export_name
    try:
        limits = await get_wasm_runtime_limits_for_extension(extension.id)
        payload = await _read_api_payload(
            request,
            path_params,
            max_body_bytes=limits["wasm_runtime_max_request_bytes"],
        )
        context, owner_id = await _wasm_route_context(extension, route_config, payload)
        if (
            nested
            and core_app_extra.wasm_extension_registry.get(extension.id)
            is not extension
        ):
            raise PermissionError("WASM target changed during dispatch.")
        result = await invoke_wasm_extension_export(
            extension.id,
            export_name,
            payload.data,
            user=account,
            access_token=access_token,
            context=context,
            owner_id=owner_id,
            trigger_type="extension" if nested else "http",
            method=request.method,
            path=request.url.path,
            request_id=request.headers.get("x-request-id"),
            # The raw body was bounded above. Also bound the merged peer payload.
            request_bytes=None if nested else payload.request_bytes,
            context_data={"origin": _request_origin(request)},
        )
    except WasmRequestBodyTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await wasm_api_response(extension.id, route_config, result, limits)


async def _read_api_payload(
    request: Request,
    path_params: dict[str, str],
    *,
    max_body_bytes: int,
) -> WasmRoutePayload:
    payload = _read_api_path_params(request, path_params)
    payload.update(_read_api_query_params(request))
    request_bytes: int | None = None
    if request.method in {"POST", "PUT", "PATCH"}:
        body, request_bytes = await _read_json_object_with_size(
            request,
            max_body_bytes=max_body_bytes,
        )
        payload.update(body)
    return WasmRoutePayload(payload, request_bytes)


async def _wasm_route_context(
    extension: WasmExtension,
    route_config: WasmAPIRouteConfig,
    payload: WasmRoutePayload,
) -> tuple[str, str | None]:
    if route_config.auth == "admin":
        return "admin", f"extension:{extension.id}"
    owner_context = route_config.owner_context
    if not owner_context:
        return "user", None
    source_id = payload.data.get(owner_context.id_param)
    if not isinstance(source_id, str) or not source_id:
        raise PermissionError("WASM owner-context route source is missing.")
    owner_id = await storage_get_row_owner_id(
        extension.id,
        owner_context.table,
        source_id,
    )
    if not owner_id:
        raise PermissionError("WASM owner-context route source was not found.")
    return "event", owner_id


async def _read_json_object(
    request: Request,
    *,
    max_body_bytes: int | None = None,
) -> dict[str, Any]:
    body, _ = await _read_json_object_with_size(
        request,
        max_body_bytes=(
            settings.wasm_runtime_max_request_bytes
            if max_body_bytes is None
            else max_body_bytes
        ),
    )
    return body


async def _read_json_object_with_size(
    request: Request,
    *,
    max_body_bytes: int,
) -> tuple[dict[str, Any], int]:
    body = await _read_limited_body(request, max_body_bytes=max_body_bytes)
    if not body:
        return {}, 0
    value = json.loads(body)
    if not isinstance(value, dict):
        raise TypeError("WASM extension API payload must be a JSON object.")
    return value, len(body)


async def _read_limited_body(request: Request, *, max_body_bytes: int) -> bytes:
    content_length = _request_content_length(request)
    if _wasm_request_too_large(content_length, max_body_bytes):
        raise WasmRequestBodyTooLargeError(
            f"WASM extension request is too large: {content_length} bytes."
        )

    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        size += len(chunk)
        if _wasm_request_too_large(size, max_body_bytes):
            raise WasmRequestBodyTooLargeError(
                f"WASM extension request is too large: {size} bytes."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _read_api_path_params(
    request: Request,
    path_params: dict[str, str],
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in request.path_params.items():
        target = path_params.get(key) or _snake_to_camel(key)
        payload[target] = value
    return payload


def _read_api_query_params(request: Request) -> dict[str, Any]:
    return {_snake_to_camel(key): value for key, value in request.query_params.items()}


def _request_content_length(request: Request) -> int | None:
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit():
        return int(content_length)
    return None


def _wasm_request_too_large(size: int | None, max_body_bytes: int) -> bool:
    return size is not None and max_body_bytes > 0 and size > max_body_bytes


def _request_origin(request: Request) -> str | None:
    origin = request.headers.get("origin")
    if not origin:
        return None
    return origin[:256]


def _wasm_extension_api_export(extension: WasmExtension, export_name: Any) -> str:
    if not isinstance(export_name, str) or not export_name:
        raise ValueError(f"Invalid API export for WASM extension '{extension.id}'.")

    for export in extension.exports:
        if export.name != export_name:
            continue
        if export.visibility in {"public", "authenticated"}:
            return export_name
        raise PermissionError(f"WASM export '{export_name}' is not callable over HTTP.")
    raise KeyError(f"WASM extension '{extension.id}' has no export '{export_name}'.")


def _wasm_extension_api_method(extension: WasmExtension, method: Any) -> str:
    if not isinstance(method, str):
        raise ValueError(f"Invalid API method for WASM extension '{extension.id}'.")
    method = method.upper()
    if method not in _WASM_EXTENSION_API_METHODS:
        raise ValueError(f"Unsupported API method for WASM extension '{extension.id}'.")
    return method


def _wasm_extension_api_path(extension: WasmExtension, path: Any) -> str:
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"Invalid API path for WASM extension '{extension.id}'.")
    if path == "/":
        return f"/api/v1/ext/{extension.id}"
    return f"/api/v1/ext/{extension.id}{path}"


def _wasm_extension_route_auth(extension: WasmExtension, auth: Any) -> str:
    if auth in {"public", "user", "admin"}:
        return auth
    raise ValueError(f"Invalid route auth for WASM extension '{extension.id}'.")


def _has_route(app: FastAPI, route_path: str, method: str) -> bool:
    for route in app.routes:
        if getattr(route, "path", None) != route_path:
            continue
        methods = getattr(route, "methods", set()) or set()
        if method in methods:
            return True
    return False


def _wasm_extension_api_route_registration(
    extension: WasmExtension,
    route_config: WasmAPIRouteConfig,
) -> WasmAPIRouteRegistration:
    method = _wasm_extension_api_method(extension, route_config.method)
    route_path = _wasm_extension_api_path(extension, route_config.path)
    return WasmAPIRouteRegistration(
        route_config=route_config,
        method=method,
        route_path=route_path,
        export_name=_wasm_extension_api_export(extension, route_config.export),
        path_params=route_config.path_params,
        auth=_wasm_extension_route_auth(extension, route_config.auth),
        route_name=_wasm_extension_api_route_name(extension.id, method, route_path),
    )


def _remove_wasm_extension_api_routes(app: FastAPI, ext_id: str) -> bool:
    removed = False
    for route in list(app.router.routes):
        if not _is_wasm_extension_api_route(route, ext_id):
            continue
        app.router.routes.remove(route)
        removed = True
    return removed


def _is_wasm_extension_api_route(route: Any, ext_id: str) -> bool:
    route_name = getattr(route, "name", None)
    if not isinstance(route_name, str) or not route_name.startswith(f"{ext_id}:"):
        return False
    route_name_parts = route_name.split(":", 2)
    if len(route_name_parts) != 3:
        return False
    _, route_method, named_route_path = route_name_parts
    if route_method not in _WASM_EXTENSION_API_METHODS:
        return False

    route_path = getattr(route, "path", None)
    if not isinstance(route_path, str):
        return False

    if route_method == "GET" and route_path.startswith(f"/ext-manifest/{ext_id}/"):
        return named_route_path == route_path
    route_prefix = f"/api/v1/ext/{ext_id}"
    if route_path != route_prefix and not route_path.startswith(f"{route_prefix}/"):
        return False
    return named_route_path == route_path


def _prepare_wasm_extension_api_route(
    app: FastAPI,
    route_path: str,
    method: str,
    route_name: str,
) -> bool:
    for route in list(app.router.routes):
        if getattr(route, "path", None) != route_path:
            continue
        methods = getattr(route, "methods", set()) or set()
        if method not in methods:
            continue
        if getattr(route, "name", None) != route_name:
            return False
        app.router.routes.remove(route)
        return True
    return True


def _wasm_extension_api_route_name(ext_id: str, method: str, route_path: str) -> str:
    return f"{ext_id}:{method}:{route_path}"


def _snake_to_camel(value: str) -> str:
    head, *tail = value.split("_")
    return head + "".join(part.capitalize() for part in tail)


def _path_template_pattern(path: str) -> str:
    pattern = re.sub(r"\\{[^/{}]+\\}", r"[^/]+", re.escape(path))
    return f"^{pattern}$"
