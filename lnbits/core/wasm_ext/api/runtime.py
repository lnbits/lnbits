from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from pydantic import BaseModel, ValidationError

from .host import ExtensionHostAPI
from .models import ExtensionAPIMethod
from .registry import list_extension_api_methods

HostImport = Callable[..., Awaitable[dict[str, Any]]]


class ExtensionAPIHost:
    def __init__(
        self,
        api: ExtensionHostAPI,
        *,
        api_cls: type[ExtensionHostAPI] = ExtensionHostAPI,
    ) -> None:
        self.api = api
        self.methods = list_extension_api_methods(api_cls)
        self._methods_by_host_name = self._index_methods(self.methods)

    async def invoke(
        self,
        host_name: str,
        payload: Mapping[str, Any] | BaseModel | None = None,
    ) -> dict[str, Any]:
        method = self._require_method(host_name)
        from lnbits.core.services.extensions import record_wasm_invocation_host_call

        storage = self.api.storage
        try:
            record_wasm_invocation_host_call(self.api.invocation_id, method.method_id)
            if storage.active and not (
                method.method_id.startswith(("storage.", "utils.lightning."))
                or (method.namespace == "nostr" and not method.required_permission)
                or method.method_id
                in {
                    "system.now",
                    "system.log",
                    "system.random_id",
                    "system.settings",
                }
            ):
                raise PermissionError(
                    f"'{method.method_id}' is prohibited during a storage transaction."
                )
            request = self._request_model(method, payload)
        except Exception as exc:
            await storage.abort("host call rejected")
            if method.namespace in {"storage", "assets"} and isinstance(
                exc, ValidationError
            ):
                # Pydantic embeds input values in its error descriptions.
                raise ValueError(f"Invalid {method.namespace} request.") from None
            raise
        handler = _resolve_attr_path(self.api, method.python_name)
        response = handler(request)
        if inspect.isawaitable(response):
            response = await response
        if method.namespace == "assets":
            limit = self.api.runtime_limits.get("wasm_runtime_max_response_bytes")
            if limit:
                data = getattr(response, "data", None)
                size = (
                    len(data)
                    if isinstance(data, bytes)
                    else len(response.model_dump_json().encode())
                )
                if size > limit:
                    raise ValueError("Asset exceeds WASM response limit.")
        return self._response_payload(method, response)

    def imports(self) -> dict[str, HostImport]:
        return self.imports_for_interface("host")

    def import_object(self) -> dict[str, dict[str, HostImport]]:
        interfaces = sorted({method.host_interface for method in self.methods})
        return {
            f"lnbits:extension/{interface}": self.imports_for_interface(interface)
            for interface in interfaces
        }

    def imports_for_interface(self, host_interface: str) -> dict[str, HostImport]:
        return {
            _snake_to_camel(method.host_name): self._make_import(method)
            for method in self.methods
            if method.host_interface == host_interface
        }

    def _make_import(self, method: ExtensionAPIMethod) -> HostImport:
        async def host_import(
            payload: Mapping[str, Any] | BaseModel | None = None,
        ) -> dict[str, Any]:
            return await self.invoke(method.method_id, payload)

        return host_import

    def _require_method(self, host_name: str) -> ExtensionAPIMethod:
        method = self._methods_by_host_name.get(host_name)
        if not method:
            raise KeyError(f"Unknown extension host function '{host_name}'.")
        return method

    @staticmethod
    def _index_methods(
        methods: list[ExtensionAPIMethod],
    ) -> dict[str, ExtensionAPIMethod]:
        index: dict[str, ExtensionAPIMethod] = {}
        for method in methods:
            for host_name in {
                method.method_id,
                f"{method.host_interface}:{method.host_name}",
                method.host_name,
                _snake_to_camel(method.host_name),
                method.host_name.replace("_", "-"),
            }:
                index[host_name] = method
        return index

    @staticmethod
    def _request_model(
        method: ExtensionAPIMethod,
        payload: Mapping[str, Any] | BaseModel | None,
    ) -> BaseModel:
        if isinstance(payload, method.request_model):
            return payload
        if isinstance(payload, BaseModel):
            payload = payload.model_dump()
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise TypeError(
                f"Host function '{method.host_name}' expects an object payload."
            )
        data = {_to_snake(key): value for key, value in payload.items()}
        if isinstance(data.get("extra"), list):
            data["extra"] = dict(data["extra"])
        if isinstance(data.get("headers"), list):
            data["headers"] = dict(data["headers"])
        return method.request_model.model_validate(data)

    @staticmethod
    def _response_payload(
        method: ExtensionAPIMethod,
        response: Any,
    ) -> dict[str, Any]:
        if not isinstance(response, method.response_model):
            response = method.response_model.model_validate(response)
        if method.method_id == "system.settings":
            return response.model_dump(by_alias=True)
        payload = response.model_dump()
        if method.method_id in {"http.request", "extension.api.request"} and isinstance(
            payload.get("headers"), Mapping
        ):
            payload["headers"] = list(payload["headers"].items())
        return {_snake_to_camel(key): value for key, value in payload.items()}


def _snake_to_camel(value: str) -> str:
    head, *tail = value.split("_")
    return head + "".join(part.capitalize() for part in tail)


def _to_snake(value: str) -> str:
    value = value.replace("-", "_")
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value).lower()


def _resolve_attr_path(value: Any, path: str) -> Any:
    for part in path.split("."):
        value = getattr(value, part)
    return value
