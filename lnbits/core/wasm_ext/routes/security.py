from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, NoReturn
from uuid import uuid4

from fastapi import Depends, HTTPException, Request
from loguru import logger

from lnbits.core.models import Account
from lnbits.decorators import (
    check_account_exists,
    check_admin,
    check_user_extension_access,
)
from lnbits.helpers import template_renderer
from lnbits.settings import settings
from lnbits.utils.cache import cache

from ..wasm.loader import WasmExtension

WASM_FRAME_TOKEN_EXPIRY_SECONDS = 60


def require_wasm_extension_admin(
    ext_id: str,
) -> Callable[[Account], Awaitable[Account]]:
    async def check_access(
        account: Annotated[Account, Depends(check_account_exists)],
    ) -> Account:
        if account.is_admin_id or not settings.is_admin_extension(ext_id):
            return await check_admin(account)
        access = await check_user_extension_access(account.id, ext_id)
        if not access.success:
            raise HTTPException(status_code=403, detail=access.message)
        return account

    return check_access


def wasm_extension_wrapper_response(
    request: Request,
    extension: WasmExtension,
    auth: str,
    user_json: str | None,
    hide_header: bool = False,
    web_manifest: str | None = None,
) -> Any:
    public = auth == "public"
    response = template_renderer().TemplateResponse(
        request,
        "wasm_extension.html",
        {
            "extension": extension,
            "public": public,
            "hide_header": public and hide_header,
            "web_manifest": web_manifest if public else None,
            "user": user_json,
        },
    )
    response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    return response


def wasm_extension_frame_csp(request: Request, extension: WasmExtension) -> str:
    origin = str(request.base_url).rstrip("/")
    extension_assets = f"{origin}/ext-assets/{extension.id}/"
    return (
        "sandbox allow-scripts allow-pointer-lock; "
        "default-src 'none'; "
        f"script-src {extension_assets}; "
        "script-src-attr 'none'; "
        f"style-src {extension_assets}; "
        "style-src-attr 'none'; "
        f"img-src {extension_assets} data:; "
        f"font-src {extension_assets}; "
        "connect-src 'none'; "
        "form-action 'none'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-src 'none'; "
        "worker-src 'none'; "
        f"media-src {extension_assets}; "
        "manifest-src 'none'; "
        "frame-ancestors 'self'"
    )


def wasm_extension_frame_url(
    extension: WasmExtension, frame_path: str, user_id: str | None
) -> str:
    token = _create_wasm_extension_frame_token(extension, frame_path, user_id)
    return f"{frame_path}?frame_token={token}"


def consume_wasm_extension_frame_token(
    request: Request,
    extension: WasmExtension,
    frame_path: str,
    user_id: str | None,
) -> None:
    token = request.query_params.get("frame_token")
    if not token:
        _raise_wasm_extension_frame_not_found(extension, frame_path, "missing")

    cache_key = _wasm_extension_frame_token_cache_key(token)
    token_data = cache.get(cache_key)
    if (
        not isinstance(token_data, dict)
        or token_data.get("extension_id") != extension.id
        or token_data.get("frame_path") != frame_path
    ):
        _raise_wasm_extension_frame_not_found(
            extension, frame_path, "unknown or expired"
        )

    token_user_id = token_data.get("user_id")
    if token_user_id and token_user_id != user_id:
        _raise_wasm_extension_frame_not_found(extension, frame_path, "wrong user")

    cache.pop(cache_key)


def _create_wasm_extension_frame_token(
    extension: WasmExtension,
    frame_path: str,
    user_id: str | None,
) -> str:
    token = uuid4().hex
    cache.set(
        _wasm_extension_frame_token_cache_key(token),
        {
            "extension_id": extension.id,
            "frame_path": frame_path,
            "user_id": user_id,
        },
        expiry=WASM_FRAME_TOKEN_EXPIRY_SECONDS,
    )
    return token


def _wasm_extension_frame_token_cache_key(token: str) -> str:
    return f"wasm-frame-token:{token}"


def _raise_wasm_extension_frame_not_found(
    extension: WasmExtension,
    frame_path: str,
    reason: str,
) -> NoReturn:
    logger.warning(
        f"WASM frame token {reason} for extension '{extension.id}' at '{frame_path}'."
    )
    raise HTTPException(status_code=404, detail="Not found")
