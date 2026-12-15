from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError

from ..wasm.config import WasmExtensionConfig
from .assets import WASM_EXTENSION_STATIC_MIME_TYPES

ManifestSource = Callable[[Request], Awaitable[dict[str, Any] | Response]]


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
    return _page_path(request).removesuffix("/").replace("/ext/", "/ext-manifest/", 1)


def register_web_manifest_routes(
    app: FastAPI,
    config: WasmExtensionConfig,
    sources: dict[str, ManifestSource],
) -> None:
    if not any(ui.web_manifest for ui in config.ui_routes):
        return

    # Match the first UI route, including pages that opted out. Otherwise a
    # later parameterized route could supply a manifest for a different page.
    for ui in config.ui_routes:
        ui_path = ui.path.rstrip("/")
        if not ui_path.startswith(f"/{config.id}/"):
            continue
        path = f"/ext-manifest{ui_path}"
        invoke = sources.get(ui.web_manifest) if ui.web_manifest else None
        app.add_api_route(
            path,
            _manifest_endpoint(config.id, invoke),
            methods=["GET"],
            name=f"{config.id}:GET:{path}",
            include_in_schema=False,
        )


def _manifest_endpoint(
    ext_id: str, invoke: ManifestSource | None
) -> Callable[[Request], Awaitable[JSONResponse]]:
    async def serve_web_manifest(request: Request) -> JSONResponse:
        if invoke is None:
            raise HTTPException(404, "Not found")
        if request.query_params:
            raise HTTPException(400, "Web manifests only accept path parameters.")
        page = _page_path(request).replace("/ext-manifest/", "/ext/", 1)
        result = await invoke(request)
        try:
            manifest = _WebManifest.model_validate(result)
        except ValidationError as exc:
            raise HTTPException(500, "Invalid WASM web manifest.") from exc

        data = manifest.model_dump(exclude_none=True)
        # Scope matches URL prefixes. Keep the existing app ID, but end the
        # launch path at a segment boundary so /42/ cannot cover /420/.
        launch = f"{page}/"
        data.update(id=page, start_url=launch, scope=launch)
        for shortcut in data["shortcuts"]:
            shortcut["url"] = launch
        for icon in data["icons"]:
            icon["type"] = _icon_type(ext_id, icon["src"])
        return JSONResponse(
            data,
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    return serve_web_manifest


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
