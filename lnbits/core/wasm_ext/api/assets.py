from __future__ import annotations

import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from lnbits.core.crud.assets import (
    delete_user_asset,
    get_public_asset,
    get_public_asset_info,
    get_user_asset,
    get_user_asset_info,
    get_user_assets,
    update_user_asset_info,
)
from lnbits.core.crud.extensions import get_installed_extension
from lnbits.core.db import core_app_extra, db
from lnbits.core.models.assets import AssetInfo
from lnbits.core.services.assets import (
    check_asset_quota,
    decode_asset_thumbnail,
    prepare_user_asset,
    read_asset_upload,
    save_user_asset,
)
from lnbits.db import Connection, Filters
from lnbits.decorators import check_user_extension_access
from lnbits.settings import settings

from .registry import extension_api_method

if TYPE_CHECKING:
    from fastapi import UploadFile

    from .host import ExtensionHostAPI


_Response = TypeVar("_Response", bound=BaseModel)


class AssetLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[0-9a-f]{32}$")


class AssetQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=2**32 - 1)


class AssetUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00\r\n]+$")
    mime_type: str = Field(min_length=1, max_length=128)
    data: bytes = Field(strict=True)
    is_public: bool | None = None


class AssetChange(AssetLookup):
    name: str | None = Field(
        default=None, min_length=1, max_length=255, pattern=r"^[^\x00\r\n]+$"
    )
    is_public: bool | None = None


class AssetMetadata(BaseModel):
    id: str
    name: str
    mime_type: str
    size_bytes: int
    is_public: bool


class AssetPage(BaseModel):
    items: list[AssetMetadata]
    total: int


class AssetContent(BaseModel):
    mime_type: str
    data: bytes


class AssetDeleted(BaseModel):
    ok: bool = True


class ExtensionAssetsAPI:
    def __init__(self, api: ExtensionHostAPI) -> None:
        self.api = api
        self.ext_id = api.extension_id
        self.extension = core_app_extra.wasm_extension_registry.get(self.ext_id)
        # Background jobs and socket callbacks can also have a real user ID.
        self.user_id = api.user_id if api.context == "user" else None

    @extension_api_method(
        method_id="assets.list",
        namespace="assets",
        name="List images",
        host_interface="assets",
        host_name="list",
        sdk_name="list",
        description="List this extension's images for the interactive user.",
        required_permission="assets",
    )
    async def list(self, request: AssetQuery) -> AssetPage:
        user_id = self._interactive_user()
        async with self._access() as conn:
            page = await get_user_assets(
                user_id,
                Filters(limit=request.limit, offset=request.offset, sortby="id"),
                conn,
                ext_id=self.ext_id,
            )
        return self._checked_response(
            AssetPage(items=[_metadata(row) for row in page.data], total=page.total)
        )

    @extension_api_method(
        method_id="assets.get",
        namespace="assets",
        name="Get image metadata",
        host_interface="assets",
        host_name="get",
        sdk_name="get",
        description="Read metadata for an image owned by this extension and user.",
        required_permission="assets",
    )
    async def get(self, request: AssetLookup) -> AssetMetadata:
        async with self._access() as conn:
            return self._checked_response(
                _metadata(await self._owned(request.id, conn))
            )

    @extension_api_method(
        method_id="assets.get_data",
        namespace="assets",
        name="Get image",
        host_interface="assets",
        host_name="get_data",
        sdk_name="getData",
        description="Read an owned image or a public image by ID.",
        required_permission="assets",
        require_auth=False,
    )
    async def get_data(self, request: AssetLookup) -> AssetContent:
        async with self._access() as conn:
            asset = None
            if self.user_id:
                asset = await get_user_asset(
                    self.user_id, request.id, conn, ext_id=self.ext_id
                )
            if not asset:
                asset = await get_public_asset(request.id, conn)
        if not asset:
            raise KeyError("Asset not found.")
        return self._checked_response(
            AssetContent(mime_type=asset.mime_type, data=asset.data)
        )

    @extension_api_method(
        method_id="assets.get_thumbnail",
        namespace="assets",
        name="Get thumbnail",
        host_interface="assets",
        host_name="get_thumbnail",
        sdk_name="getThumbnail",
        description="Read an owned or public thumbnail by ID.",
        required_permission="assets",
        require_auth=False,
    )
    async def get_thumbnail(self, request: AssetLookup) -> AssetContent:
        async with self._access() as conn:
            info = None
            if self.user_id:
                info = await get_user_asset_info(
                    self.user_id, request.id, conn, ext_id=self.ext_id
                )
            if not info:
                info = await get_public_asset_info(request.id, conn)
        if not info:
            raise KeyError("Asset not found.")
        data, mime_type = decode_asset_thumbnail(info.thumbnail_base64)
        return self._checked_response(AssetContent(mime_type=mime_type, data=data))

    @extension_api_method(
        method_id="assets.upload",
        namespace="assets",
        name="Upload image",
        host_interface="assets",
        host_name="upload",
        sdk_name="upload",
        description="Upload an image for the interactive user. Private by default.",
        required_permission="assets",
    )
    async def upload(self, request: AssetUpload) -> AssetMetadata:
        user_id = self._interactive_user()
        limit = self.api.runtime_limits.get("wasm_runtime_max_request_bytes")
        if limit and len(request.data) > limit:
            raise ValueError("Image exceeds WASM request limit.")
        with self._mutation():
            await self._check_upload_quota(user_id)
            return await self._save_upload(user_id, request)

    async def upload_file(self, file: UploadFile, is_public: bool) -> AssetMetadata:
        self.api.require_permission("assets")
        user_id = self._interactive_user()
        await self._check_upload_quota(user_id)
        request = AssetUpload(
            name=file.filename or "unnamed",
            mime_type=file.content_type or "",
            data=await read_asset_upload(file),
            is_public=is_public,
        )
        return await self._save_upload(user_id, request)

    @extension_api_method(
        method_id="assets.update",
        namespace="assets",
        name="Update image",
        host_interface="assets",
        host_name="update",
        sdk_name="update",
        description="Rename an owned image or change its visibility.",
        required_permission="assets",
    )
    async def update(self, request: AssetChange) -> AssetMetadata:
        user_id = self._interactive_user()
        with self._mutation():
            async with self._access() as conn:
                asset = await self._owned(request.id, conn)
                if request.name is not None:
                    asset.name = request.name
                if request.is_public is not None:
                    asset.is_public = request.is_public
                response = self._checked_response(_metadata(asset))
                self._check_write()
                await update_user_asset_info(
                    asset, user_id=user_id, ext_id=self.ext_id, conn=conn
                )
        return response

    @extension_api_method(
        method_id="assets.delete",
        namespace="assets",
        name="Delete image",
        host_interface="assets",
        host_name="delete",
        sdk_name="delete",
        description="Delete an image owned by this extension and user.",
        required_permission="assets",
    )
    async def delete(self, request: AssetLookup) -> AssetDeleted:
        user_id = self._interactive_user()
        with self._mutation():
            async with self._access() as conn:
                response = self._checked_response(AssetDeleted())
                self._check_write()
                if not await delete_user_asset(
                    user_id, request.id, conn, ext_id=self.ext_id
                ):
                    raise KeyError("Asset not found.")
        return response

    @contextmanager
    def _mutation(self) -> Iterator[None]:
        from lnbits.core.services.extensions import cancellable_wasm_host_call

        with cancellable_wasm_host_call(self.api.invocation_id):
            self._check_write()
            yield

    def _check_write(self) -> None:
        if not self.api.invocation_id:
            return
        from lnbits.core.services.extensions import wasm_invocation_stop_requested

        if wasm_invocation_stop_requested(self.api.invocation_id):
            raise PermissionError("WASM invocation has stopped.")
        deadline = self.api.storage.execution_deadline
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("WASM execution time limit exceeded.")

    async def _check_upload_quota(self, user_id: str) -> None:
        async with self._access() as conn:
            await check_asset_quota(user_id, conn)

    async def _save_upload(self, user_id: str, request: AssetUpload) -> AssetMetadata:
        asset = await prepare_user_asset(
            user_id,
            request.name,
            request.mime_type,
            request.data,
            request.is_public is True,
            ext_id=self.ext_id,
        )
        async with self._access() as conn:
            response = self._checked_response(_metadata(asset))
            await save_user_asset(asset, conn, before_insert=self._check_write)
        return response

    def _checked_response(self, response: _Response) -> _Response:
        # Mutations must check the exact response before the auto-committing write.
        limit = self.api.runtime_limits.get("wasm_runtime_max_response_bytes")
        if limit:
            size = (
                len(response.data)
                if isinstance(response, AssetContent)
                else len(response.model_dump_json().encode())
            )
            if size > limit:
                raise ValueError("Asset exceeds WASM response limit.")
        return response

    def _interactive_user(self) -> str:
        if not self.user_id:
            raise PermissionError("Assets require an authenticated user route.")
        return self.user_id

    async def _owned(self, asset_id: str, conn: Connection) -> AssetInfo:
        asset = await get_user_asset_info(
            self._interactive_user(), asset_id, conn, ext_id=self.ext_id
        )
        if not asset:
            raise KeyError("Asset not found.")
        return asset

    @asynccontextmanager
    async def _access(self) -> AsyncIterator[Connection]:
        # A grant can change while a guest runs or a browser page stays open.
        async with db.connect() as conn:
            installed = await get_installed_extension(self.ext_id, conn)
            if (
                not installed
                or not installed.active
                or settings.lnbits_extensions_deactivate_all
                or not self.extension
                or core_app_extra.wasm_extension_registry.get(self.ext_id)
                is not self.extension
                or not any(p.id == "assets" for p in installed.permissions)
            ):
                raise PermissionError("Asset access denied.")
            if self.user_id:
                access = await check_user_extension_access(
                    self.user_id, self.ext_id, conn
                )
                if not access.success:
                    raise PermissionError("Asset access denied.")
            yield conn


def _metadata(asset: AssetInfo) -> AssetMetadata:
    return AssetMetadata.model_validate(asset, from_attributes=True)
