from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError

from ..wasm.config import WasmAPIRouteConfig, WasmExtensionConfig
from .assets import WASM_EXTENSION_STATIC_MIME_TYPES


class _ManifestIcon(BaseModel):
    src: str = Field(max_length=512)
    sizes: str = Field(pattern=r"^[1-9][0-9]{0,3}x[1-9][0-9]{0,3}$")
    purpose: Literal["any", "maskable", "monochrome"] = "any"


class _ManifestLabel(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    short_name: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=512)


class _WebManifest(_ManifestLabel):
    display: Literal["standalone", "minimal-ui", "browser"] = "standalone"
    theme_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    background_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    icons: list[_ManifestIcon] = Field(min_length=1, max_length=8)
    shortcuts: list[_ManifestLabel] = Field(default_factory=list, max_length=1)


def web_manifest_path(request: Request) -> str:
    return _page_path(request).replace("/ext/", "/ext-manifest/", 1)


def register_web_manifest_routes(
    app: FastAPI,
    config: WasmExtensionConfig,
    source: WasmAPIRouteConfig,
    invoke: Callable[[Request], Awaitable[dict[str, Any] | Response]],
) -> None:
    if source.method != "GET" or source.auth != "public":
        return

    async def serve_web_manifest(request: Request) -> JSONResponse:
        if request.query_params:
            raise HTTPException(400, "Web manifests only accept path parameters.")
        page = _page_path(request).replace("/ext-manifest/", "/ext/", 1)
        result = await invoke(request)
        try:
            manifest = _WebManifest.model_validate(result)
        except ValidationError as exc:
            raise HTTPException(500, "Invalid WASM web manifest.") from exc

        data = manifest.model_dump(exclude_none=True)
        data.update(id=page, start_url=page, scope=page)
        for shortcut in data["shortcuts"]:
            shortcut["url"] = page
        for icon in data["icons"]:
            icon["type"] = _icon_type(config.id, icon["src"])
        return JSONResponse(
            data,
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    # Keep arbitrary guest JSON out of the parent document's manifest.
    for ui in config.ui_routes:
        if ui.web_manifest == source.path:
            path = f"/ext-manifest{ui.path}"
            app.add_api_route(
                path,
                serve_web_manifest,
                methods=["GET"],
                name=f"{config.id}:GET:{path}",
                include_in_schema=False,
            )


def _page_path(request: Request) -> str:
    # ASGI has decoded path parameters. Encode them again without the query.
    path: str = request.scope["path"]
    if "\\" in path or any(part in {".", ".."} for part in path.split("/")):
        raise HTTPException(400, "Invalid web manifest path parameter.")
    return quote(path)


def _icon_type(ext_id: str, src: str) -> str:
    prefix = f"/ext-assets/{ext_id}/"
    if (
        not src.startswith(prefix)
        or quote(src) != src
        or any(
            part in {"", ".", "..", "_lnbits"} for part in src[len(prefix) :].split("/")
        )
    ):
        raise HTTPException(500, "Invalid WASM web manifest icon.")
    mime = WASM_EXTENSION_STATIC_MIME_TYPES.get("." + src.rsplit(".", 1)[-1])
    if not mime or not mime.startswith("image/"):
        raise HTTPException(500, "Invalid WASM web manifest icon.")
    return mime
