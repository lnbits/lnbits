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


class WasmRouteOwnerContext(_StrictWasmModel):
    table: StrictStr
    id_param: StrictStr = Field(..., alias="idParam")


class WasmAPIRouteConfig(_StrictWasmModel):
    method: Literal["DELETE", "GET", "PATCH", "POST", "PUT"]
    path: StrictStr
    export: StrictStr
    auth: Literal["public", "user", "admin"]
    path_params: dict[str, StrictStr] = Field(default_factory=dict)
    owner_context: WasmRouteOwnerContext | Literal["websocket-handshake"] | None = (
        Field(None, alias="ownerContext")
    )
    response_media_type: StrictStr | None = Field(
        None, pattern=r"^application/(?:json|[a-z0-9][a-z0-9.-]*\+json)$"
    )
    openapi: StrictStr | None = None

    @model_validator(mode="after")
    def validate_route_options(self):
        if self.auth == "admin" and self.owner_context is not None:
            raise ValueError("Admin routes use the extension owner.")
        if self.response_media_type and (self.method != "GET" or self.auth != "public"):
            raise ValueError("Document responses require public GET routes.")
        if self.owner_context == "websocket-handshake" and (
            self.auth != "public"
            or self.method != "GET"
            or self.path not in {"/", "/{token}"}
        ):
            raise ValueError(
                "Handshake context requires a public GET on a listener URL."
            )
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

    @model_validator(mode="after")
    def validate_event_handlers(self):
        event_exports = {e.name for e in self.wasm.exports if e.visibility == "event"}
        permissions = {p.id for p in self.permissions}
        for field, callback, permission in (
            ("onWebSocket", self.events.on_websocket, "websocket.connect"),
            ("onWebSocketClient", self.events.on_websocket_client, "websocket.listen"),
        ):
            if callback is not None and callback not in event_exports:
                raise ValueError(f"{field} must name an event export.")
            if permission in permissions and not callback:
                raise ValueError(f"{permission} requires an {field} event export.")
        public_exports = {e.name for e in self.wasm.exports if e.visibility == "public"}
        for route in self.api_routes:
            if route.owner_context == "websocket-handshake" and (
                "websocket.listen" not in permissions
                or route.export not in public_exports
            ):
                raise ValueError(
                    "Handshake routes require websocket.listen and a public export."
                )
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
