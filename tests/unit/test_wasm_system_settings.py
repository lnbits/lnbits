import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from runpy import run_path

import pytest
from wasmtime import Config, Engine, Store, component

from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.registry import get_extension_api_method
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.wasm.host import add_extension_host_imports
from lnbits.settings import AdminUISettings, Settings, UserUISettings


@pytest.mark.anyio
@pytest.mark.parametrize(
    "context,user_id,owner_id,include_user",
    [
        ("user", None, None, False),
        ("user", "alice", None, True),
        ("admin", None, "extension:demo", True),
        ("event", None, "public-route-owner", True),
        ("event", None, None, True),
        ("schedule", "alice", None, True),
        ("schedule", None, "extension:demo", True),
        ("websocket", None, "socket-owner", True),
        ("websocket-handshake", None, "socket-owner", True),
    ],
)
async def test_settings_follow_host_context(
    settings: Settings, monkeypatch, context, user_id, owner_id, include_user
):
    monkeypatch.setattr(settings, "lnbits_denomination", "credits")
    monkeypatch.setattr(settings, "lnbits_site_title", 'Café "Lightning"')
    monkeypatch.setattr(settings, "lnbits_service_fee_wallet", "private-fee-wallet")
    monkeypatch.setattr(settings, "first_install_token", "private-setup-token")
    host = ExtensionAPIHost(
        ExtensionHostAPI(
            "demo", [], context=context, user_id=user_id, owner_id=owner_id
        )
    )
    result = await host.invoke("system.settings")
    data = json.loads(result["settingsJson"])
    expected = settings.to_public().model_dump(by_alias=True)
    if include_user:
        expected.update(
            UserUISettings.from_settings(settings).model_dump(by_alias=True)
        )
    assert data == expected
    assert data["denomination"] == "credits"
    assert data["siteTitle"] == 'Café "Lightning"'
    assert ("hasHoldinvoice" in data) is include_user
    assert data.keys().isdisjoint(
        AdminUISettings.from_settings(settings).model_dump(by_alias=True)
    )
    assert "private-fee-wallet" not in result["settingsJson"]
    assert "private-setup-token" not in result["settingsJson"]
    assert "hasFirstInstallToken" not in data


@pytest.mark.anyio
async def test_settings_wit_import(settings: Settings):
    loop = asyncio.get_running_loop()
    host = ExtensionAPIHost(ExtensionHostAPI("demo", []))

    def call_import():
        config = Config()
        config.wasm_component_model = True
        engine = Engine(config)
        store = Store(engine)
        linker = component.Linker(engine)
        add_extension_host_imports(linker, host, loop)
        compiled = component.Component(
            engine,
            """(component
              (import "lnbits:extension/host" (instance $host
                (type $record (record (field "settings-json" string)))
                (export "response" (type $response (eq $record)))
                (export "settings" (func (result $response)))))
              (alias export $host "settings" (func $settings))
              (core module $memory
                (memory (export "memory") 2)
                (func (export "realloc") (param i32 i32 i32 i32) (result i32)
                  i32.const 8))
              (core instance $mem (instantiate $memory))
              (alias core export $mem "memory" (core memory $bytes))
              (alias core export $mem "realloc" (core func $realloc))
              (core func $read (canon lower (func $settings)
                (memory $bytes) (realloc $realloc)))
              (core module $adapter
                (import "host" "read" (func $read (param i32)))
                (func (export "call") (result i32)
                  i32.const 0 call $read i32.const 0))
              (core instance $guest (instantiate $adapter
                (with "host" (instance (export "read" (func $read))))))
              (func (export "call") (result string)
                (canon lift (core func $guest "call") (memory $bytes))))""",
        )
        instance = linker.instantiate(store, compiled)
        call = instance.get_func(store, "call")
        assert call
        result = call(store)
        call.post_return(store)
        return json.loads(result)

    assert await asyncio.to_thread(call_import) == settings.to_public().model_dump(
        by_alias=True
    )


def test_settings_sdk():
    method = get_extension_api_method("system.settings")
    assert method.required_permission is None
    assert not method.require_auth
    generate = run_path(
        str(Path(__file__).parents[2] / "tools/codegen/extension_sdk_typescript.py")
    )["generate_typescript_sdk"]
    sdk = generate(method_ids=["system.settings"])
    assert "settings(): Promise<SystemSettings>" in sdk
    assert "siteTitle: string" in sdk
    assert "userActivationByEmail: boolean" in sdk
    assert "hasHoldinvoice?: boolean" in sdk
    assert "hasNodemanager" not in sdk
    assert "SystemSettings" not in generate(method_ids=["system.now"])
    # Run the generated factory on Node versions without native TypeScript support.
    factory = sdk[sdk.index("export function createExtensionSdk(") :]
    factory = factory.replace("host: ExtensionHost", "host", 1).replace(
        "): ExtensionSdk {", ") {", 1
    )
    node = shutil.which("node")
    assert node
    result = subprocess.run(  # noqa: S603
        [node, "--input-type=module", "-"],
        input=factory + """
        import assert from "node:assert/strict"
        const data = {siteTitle: "Shop", denomination: "sats", hasHoldinvoice: false}
        const raw = {settingsJson: JSON.stringify(data)}
        for (const settings of [() => raw, async () => raw]) {
          const sdk = createExtensionSdk({host: {settings}})
          assert.deepEqual(await sdk.system.settings(), data)
        }
        """,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
