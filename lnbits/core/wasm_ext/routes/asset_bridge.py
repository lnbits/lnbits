from typing import Annotated, Literal
from uuid import uuid4

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from pydantic import BaseModel, ValidationError

from lnbits.core.db import core_app_extra
from lnbits.core.services.assets import read_asset_upload
from lnbits.core.views.asset_api import asset_response
from lnbits.decorators import check_access_token, check_account_exists
from lnbits.utils.cache import cache

from ..api.assets import (
    AssetChange,
    AssetLookup,
    AssetMetadata,
    AssetQuery,
    AssetUpload,
    ExtensionAssetsAPI,
)
from ..api.host import ExtensionHostAPI
from ..wasm.loader import WasmExtension
from .api import _read_json_object

asset_bridge_router = APIRouter(prefix="/api/v1/wasm-assets", include_in_schema=False)


def asset_bridge_token(extension: WasmExtension, user_id: str | None) -> str:
    # Parent only. Bind to the actual registration, including across ID reuse.
    token = uuid4().hex
    cache.set(f"wasm-assets:{token}", (extension, user_id), expiry=3600)
    return token


async def asset_bridge(
    request: Request,
    x_lnbits_asset_frame: Annotated[str, Header()],
    access_token: Annotated[str | None, Depends(check_access_token)],
):
    binding = cache.get(f"wasm-assets:{x_lnbits_asset_frame}")
    if not binding:
        raise HTTPException(403, "Reload the extension page.")
    extension, user_id = binding
    if user_id:
        account = await check_account_exists(request, access_token)
        if account.id != user_id:
            raise HTTPException(403, "Asset access denied.")
    if core_app_extra.wasm_extension_registry.get(extension.id) is not extension:
        raise HTTPException(403, "Reload the extension page.")
    try:
        # The frame config grant is also rechecked against live permissions by
        # ExtensionAssetsAPI. No guest invocation or account token is needed.
        yield ExtensionHostAPI(extension.id, ["assets"], user_id=user_id).assets
    except PermissionError as exc:
        raise HTTPException(403, "Asset access denied.") from exc
    except KeyError as exc:
        raise HTTPException(404, "Asset not found.") from exc
    except ValidationError as exc:
        raise HTTPException(400, "Invalid asset request.") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@asset_bridge_router.post("/upload")
async def upload_asset(
    api: Annotated[ExtensionAssetsAPI, Depends(asset_bridge)],
    file: UploadFile,
    public_asset: bool = False,
) -> AssetMetadata:
    return await api.upload(
        AssetUpload(
            name=file.filename or "unnamed",
            mime_type=file.content_type or "",
            data=await read_asset_upload(file),
            is_public=public_asset,
        )
    )


@asset_bridge_router.post("/{action}", response_model=None)
async def manage_asset(
    request: Request,
    action: Literal["list", "get", "get_data", "get_thumbnail", "update", "delete"],
    api: Annotated[ExtensionAssetsAPI, Depends(asset_bridge)],
) -> BaseModel | Response:
    body = await _read_json_object(request, max_body_bytes=4096)
    if action == "list":
        return await api.list(AssetQuery.model_validate(body))
    if action == "update":
        return await api.update(AssetChange.model_validate(body))
    lookup = AssetLookup.model_validate(body)
    if action == "delete":
        return await api.delete(lookup)
    if action == "get":
        return await api.get(lookup)
    content = (
        await api.get_data(lookup)
        if action == "get_data"
        else await api.get_thumbnail(lookup)
    )
    response = asset_response(content.data, content.mime_type, "image")
    response.headers["Cache-Control"] = "no-store"
    return response
