from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    ValidationError,
    model_validator,
)
from starlette.routing import compile_path

from lnbits.core.models.extensions import EXTENSION_ID_PATTERN, ExtensionPermission
from lnbits.core.models.scheduler import SchedulePolicy

_EXTENSION_ID_RE = re.compile(EXTENSION_ID_PATTERN)


class _StrictWasmModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class WasmExtensionExport(_StrictWasmModel):
    name: StrictStr
    visibility: Literal["authenticated", "event", "public"]
    sync: StrictBool = False


class WasmRuntimeConfig(_StrictWasmModel):
    module: StrictStr
    wit: StrictStr | None = None
    world: StrictStr = ""
    exports: list[WasmExtensionExport] = Field(default_factory=list)


class WasmUIConfig(_StrictWasmModel):
    entrypoint: StrictStr | None = None
    sandbox: StrictBool | None = None


class WasmSDKConfig(_StrictWasmModel):
    frontend_js: StrictStr | None = None


class WasmUIRouteConfig(_StrictWasmModel):
    path: StrictStr
    entrypoint: StrictStr
    auth: Literal["public", "user", "admin"]
    path_params: dict[str, StrictStr] = Field(default_factory=dict)
    hide_header: StrictBool = False
    camera_preview: StrictBool = False
    web_manifest: StrictStr | None = None

    @model_validator(mode="after")
    def validate_hide_header(self):
        if self.hide_header and self.auth != "public":
            raise ValueError("hide_header is only available on public UI routes.")
        return self


class WasmRouteOwnerContext(_StrictWasmModel):
    table: StrictStr
    id_param: StrictStr = Field(..., alias="idParam")


class WasmAPIRouteConfig(_StrictWasmModel):
    method: Literal["DELETE", "GET", "PATCH", "POST", "PUT"]
    path: StrictStr
    export: StrictStr
    auth: Literal["public", "user", "admin"]
    path_params: dict[str, StrictStr] = Field(default_factory=dict)
    owner_context: WasmRouteOwnerContext | None = Field(None, alias="ownerContext")
    response_mode: Literal["json", "http"] = "json"
    openapi: StrictStr | None = None
    lightning_address_handler: StrictBool = False

    @model_validator(mode="after")
    def validate_admin_owner(self):
        if self.auth == "admin" and self.owner_context is not None:
            raise ValueError("Admin routes use the extension owner.")
        return self


class WasmEventsConfig(_StrictWasmModel):
    on_websocket: StrictStr | None = Field(None, alias="onWebSocket")
    on_websocket_client: StrictStr | None = Field(None, alias="onWebSocketClient")
    on_invoice_paid: StrictStr | None = Field(None, alias="onInvoicePaid")


class WasmExtensionConfig(_StrictWasmModel):
    id: StrictStr
    name: StrictStr
    short_description: StrictStr
    tile: StrictStr | None = None
    version: StrictStr
    min_lnbits_version: StrictStr | None = None
    max_lnbits_version: StrictStr | None = None
    extension_type: Literal["wasm"]
    wasm: WasmRuntimeConfig
    events: WasmEventsConfig = Field(
        default_factory=lambda: WasmEventsConfig.model_validate({})
    )
    ui: WasmUIConfig | None = None
    sdk: WasmSDKConfig | None = None
    openapi: StrictStr | None = None
    ui_routes: list[WasmUIRouteConfig] = Field(default_factory=list)
    api_routes: list[WasmAPIRouteConfig] = Field(default_factory=list)
    permissions: list[ExtensionPermission] = Field(default_factory=list)
    schedules: list[SchedulePolicy] = Field(default_factory=list, max_length=100)

    def redirects(self) -> list[dict]:
        return [
            {
                "from_path": "/.well-known/lnurlp",
                "redirect_to_path": route.path.removesuffix("/{username}"),
                "is_wasm": True,
            }
            for route in self.api_routes
            if route.lightning_address_handler
        ]

    @model_validator(mode="after")
    def validate_lightning_address_handler(self):
        handlers = [r for r in self.api_routes if r.lightning_address_handler]
        if not handlers:
            return self
        if len(handlers) > 1:
            raise ValueError("Only one Lightning address handler is allowed.")
        route = handlers[0]
        if (
            route.method != "GET"
            or route.auth != "public"
            or not route.path.endswith("/{username}")
            or _route_params(route.path, "lightning_address_handler") != {"username"}
            or not any(
                e.name == route.export and e.visibility == "public"
                for e in self.wasm.exports
            )
        ):
            raise ValueError("Expected a public GET handler ending in /{username}.")
        for other in self.api_routes:
            if other is route or other.method != "GET":
                continue
            if _overlaps_address_handler(route.path, other.path):
                raise ValueError(
                    f"GET {other.path} overlaps the Lightning address handler."
                )
        return self

    @model_validator(mode="after")
    def validate_web_manifests(self):
        for ui in self.ui_routes:
            if ui.web_manifest is None:
                continue
            if ui.auth != "public" or not ui.path.startswith(f"/{self.id}/"):
                raise ValueError(
                    "web_manifest requires a public UI route under the extension ID."
                )
            routes = [
                r
                for r in self.api_routes
                if r.method == "GET" and r.path == ui.web_manifest
            ]
            if (
                len(routes) != 1
                or routes[0].auth != "public"
                or routes[0].response_mode != "json"
                or not any(
                    e.name == routes[0].export and e.visibility == "public"
                    for e in self.wasm.exports
                )
            ):
                raise ValueError("web_manifest must reference a public JSON GET route.")
            if _route_params(ui.path) != _route_params(ui.web_manifest):
                raise ValueError(
                    "web_manifest must use the UI route's path parameters."
                )
        return self

    @model_validator(mode="after")
    def validate_event_handlers(self):
        event_exports = {e.name for e in self.wasm.exports if e.visibility == "event"}
        permissions = {p.id for p in self.permissions}
        for field, callback, permission in (
            ("onWebSocket", self.events.on_websocket, "websocket.connect"),
            ("onWebSocket", self.events.on_websocket, "websocket.connect_internal"),
            ("onWebSocketClient", self.events.on_websocket_client, "websocket.listen"),
        ):
            if callback is not None and callback not in event_exports:
                raise ValueError(f"{field} must name an event export.")
            if permission in permissions and not callback:
                raise ValueError(f"{permission} requires an {field} event export.")
        schedules = self.schedules
        wasm = self.wasm
        handlers = [schedule.handler for schedule in schedules]
        if len(set(handlers)) != len(handlers):
            raise ValueError("Automatic schedules must have unique handlers.")
        if wasm and not set(handlers).issubset(
            export.name for export in wasm.exports if export.visibility == "event"
        ):
            raise ValueError("Automatic schedule handlers must be event exports.")
        return self


def parse_wasm_extension_config(
    ext_id: str,
    config: dict[str, Any],
) -> WasmExtensionConfig:
    validate_wasm_extension_config_id(ext_id, config)
    try:
        return WasmExtensionConfig.model_validate(config)
    except ValidationError as exc:
        raise ValueError(
            f"Invalid WASM extension config for '{ext_id}': {exc}"
        ) from exc


def validate_wasm_extension_config_id(
    ext_id: str,
    config: dict[str, Any] | WasmExtensionConfig,
) -> str:
    if not _EXTENSION_ID_RE.fullmatch(ext_id):
        raise ValueError(f"Invalid WASM extension id '{ext_id}'.")

    config_id = (
        config.id if isinstance(config, WasmExtensionConfig) else config.get("id")
    )
    if not isinstance(config_id, str) or not config_id:
        raise ValueError(f"WASM extension '{ext_id}' config must define id.")
    if config_id != ext_id:
        raise ValueError(
            f"WASM extension id mismatch: installed as '{ext_id}' "
            f"but config declares '{config_id}'."
        )
    return config_id


def _overlaps_address_handler(handler: str, path: str) -> bool:
    # Any nonempty final segment can be a username. Match the fixed prefix
    # with the same path converters as the API router.
    prefix = handler.removesuffix("{username}")
    parent, _, last = path.rpartition("/")
    if not last:
        return False
    pattern, _, _ = compile_path(parent + "/")
    if pattern.fullmatch(prefix):
        return True
    # A trailing path converter can also consume parts of the prefix.
    if ":path}" in last:
        start, converter, _ = last.partition(":path}")
        pattern, _, _ = compile_path(f"{parent}/{start}{converter}")
        return bool(pattern.fullmatch(prefix))
    return False


def _route_params(path: str, feature: str = "web_manifest") -> set[str]:
    # Only ordinary single-segment parameters can be shared by the two routes.
    params: set[str] = set()
    if not path.startswith("/"):
        raise ValueError(f"Invalid {feature} route path.")
    for part in path[1:].split("/"):
        match = re.fullmatch(r"\{([a-zA-Z_][a-zA-Z_0-9]*)\}", part)
        if match and match[1] not in params:
            params.add(match[1])
        elif part in {".", ".."} or not re.fullmatch(r"[a-zA-Z0-9_.~-]+", part):
            raise ValueError(f"Invalid {feature} route segment.")
    return params
