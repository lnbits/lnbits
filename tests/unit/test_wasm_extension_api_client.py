from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import Response

from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.models import ExtensionApiRequest
from lnbits.core.wasm_ext.client import extensions as extension_client


@pytest.mark.parametrize(
    "path",
    [
        "https://example.com/items",
        "items",
        "/items#frag",
        "/../admin",
        "/%2e%2e/admin",
        "/%252e%252e/admin",
        "/a//b",
        "//host",
        "/a/./b",
        "/a\\b",
        "/a%2fb",
        "/items\n",
        "/a?b=1\r\n",
    ],
)
def test_wasm_extension_api_path_validation(path):
    with pytest.raises(PermissionError):
        extension_client._extension_api_path(path)


def test_wasm_extension_api_target_and_access_validation():
    assert extension_client._target_extension_id(" target_ext ") == "target_ext"
    for extension_id in ["", "../admin", "bad.ext"]:
        with pytest.raises(PermissionError, match="invalid target"):
            extension_client._target_extension_id(extension_id)

    assert extension_client._target_extension_access(["target"], "target") == {"read"}
    assert extension_client._target_extension_access(
        [{"id": "target", "access": ["read", "write", "ignored"]}],
        "target",
    ) == {"read", "write"}

    read_request = ExtensionApiRequest(
        extension_id="target",
        method="GET",
        path="/items",
        body=None,
    )
    write_request = ExtensionApiRequest(
        extension_id="target",
        method="POST",
        path="/items",
        body="{}",
    )
    extension_client._require_method_access(
        "caller",
        "target",
        {"read"},
        read_request,
    )
    with pytest.raises(PermissionError, match="cannot write"):
        extension_client._require_method_access(
            "caller",
            "target",
            {"read"},
            write_request,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("context", "trigger"),
    [
        ("event", "http"),
        ("event", "payment"),
        ("schedule", "schedule"),
        ("websocket", "websocket"),
        ("websocket-handshake", "websocket"),
        ("admin", "http"),
        ("user", "schedule"),
        ("user", "websocket"),
        ("user", "extension"),
        ("public", "http"),
    ],
)
async def test_only_interactive_user_routes(mocker, context, trigger):
    mocker.patch(
        "lnbits.core.services.extensions.cancellable_wasm_host_call",
        return_value=nullcontext(SimpleNamespace(trigger_type=trigger)),
    )
    host = ExtensionHostAPI(
        "caller",
        [{"id": "extension.api.request", "policies": ["target"]}],
        context=context,
        user_id="user",
        access_token="token",
    )
    with pytest.raises(PermissionError):
        await host.extension_api_request(
            ExtensionApiRequest(extension_id="target", path="/items", body=None)
        )


@pytest.mark.anyio
async def test_peer_checks(mocker):
    async def send(
        target="target",
        user: str | None = "user",
        credential: str | None = "token",
        **kwargs,
    ):
        return await extension_client.send_extension_api_request(
            "caller",
            [target],
            user,
            credential,
            ExtensionApiRequest(extension_id=target, path="/items", **kwargs),
        )

    with pytest.raises(PermissionError, match="authentication"):
        await send(user=None)
    with pytest.raises(PermissionError, match="access token"):
        await send(credential=None)
    with pytest.raises(PermissionError, match="self"):
        await send("caller")
    with pytest.raises(ValueError, match="body is too large"):
        await send(body="é" * 40000)
    with pytest.raises(PermissionError, match="cannot write"):
        await send(method="POST")
    with pytest.raises(PermissionError, match="method"):
        await send(method="HEAD")
    installed = SimpleNamespace(
        active=True,
        permissions=[
            SimpleNamespace(
                id="extension.api.request", policies=["target", "python", "missing"]
            )
        ],
    )
    mocker.patch.object(
        extension_client,
        "get_installed_extension",
        side_effect=lambda name: None if name == "missing" else installed,
    )
    mocker.patch.object(
        extension_client,
        "get_user_extension",
        return_value=SimpleNamespace(active=True, has_access=True),
    )
    mocker.patch.object(
        extension_client.core_app_extra.wasm_extension_registry,
        "get",
        side_effect=lambda name: None if name == "python" else object(),
    )
    for name in ("python", "missing"):
        with pytest.raises(PermissionError, match="not installed"):
            await send(name)
    mocker.patch(
        "lnbits.core.wasm_ext.routes.api.dispatch_wasm_api_request",
        return_value=Response(
            status_code=302, headers={"location": "https://example.org"}
        ),
    )
    with pytest.raises(PermissionError, match="redirect"):
        await send()
