import asyncio
import shutil
import subprocess
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from wasmtime import Config, Engine, Store, component

from lnbits.core.services.payments import fee_reserve
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.registry import get_extension_api_method
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.wasm.host import add_extension_host_imports

METHOD = "utils.fee_reserve"
MAX_U64 = 2**64 - 1


@pytest.fixture
def host():
    return ExtensionAPIHost(ExtensionHostAPI("demo", ["utils.basic"]))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "amount",
    [0, 1, 199_999, 200_000, 200_099, 200_100, 987_654, 2**53 + 1, MAX_U64],
)
async def test_external_reserve_matches_core(host, settings, monkeypatch, amount):
    monkeypatch.setattr(settings, "lnbits_reserve_fee_min", 2_000)
    monkeypatch.setattr(settings, "lnbits_reserve_fee_percent", 1.0)
    monkeypatch.setattr(settings, "lnbits_service_fee_wallet", "fee-wallet")
    monkeypatch.setattr(settings, "lnbits_service_fee", 2.0)
    assert await host.invoke(METHOD, {"amount_msat": amount}) == {
        "feeReserveMsat": fee_reserve(amount)
    }


@pytest.mark.anyio
async def test_reserve_uses_current_settings(host, settings, monkeypatch):
    request = {"amountMsat": 123_456}
    monkeypatch.setattr(settings, "lnbits_reserve_fee_min", 500)
    monkeypatch.setattr(settings, "lnbits_reserve_fee_percent", 0.0)
    assert await host.invoke(METHOD, request) == {"feeReserveMsat": 500}
    monkeypatch.setattr(settings, "lnbits_reserve_fee_min", 0)
    assert await host.invoke(METHOD, request) == {"feeReserveMsat": 0}
    monkeypatch.setattr(settings, "lnbits_reserve_fee_percent", 1.25)
    assert await host.invoke(METHOD, request) == {"feeReserveMsat": 1_543}


@pytest.mark.anyio
@pytest.mark.parametrize("amount", [-1, MAX_U64 + 1, True, 1.0, 1.5, "1", None])
async def test_reserve_requires_uint64(host, amount):
    with pytest.raises(ValidationError):
        await host.invoke(METHOD, {"amount_msat": amount})


@pytest.mark.anyio
async def test_reserve_rejects_result_overflow(host, settings, monkeypatch):
    monkeypatch.setattr(settings, "lnbits_reserve_fee_percent", 101.0)
    with pytest.raises(ValidationError):
        await host.invoke(METHOD, {"amount_msat": MAX_U64})


@pytest.mark.anyio
@pytest.mark.parametrize(
    "context,user_id,owner_id",
    [
        ("user", "alice", None),
        ("user", None, None),  # Public route
        ("admin", None, "extension:demo"),
        ("event", None, "owner"),  # Invoice paid or public owner context
        ("schedule", "alice", None),
        ("schedule", None, "extension:demo"),
        ("websocket", "alice", None),
        ("websocket", None, "extension:demo"),
    ],
)
async def test_reserve_needs_no_wallet(context, user_id, owner_id, mocker):
    wallet = mocker.patch("lnbits.core.crud.wallets.get_wallet")
    wallets = mocker.patch("lnbits.core.crud.wallets.get_wallets")
    pay = mocker.patch("lnbits.core.services.payments.pay_invoice")
    backend = mocker.patch("lnbits.core.services.payments.get_funding_source")
    api = ExtensionHostAPI(
        "demo", ["utils.basic"], context=context, user_id=user_id, owner_id=owner_id
    )
    result = await ExtensionAPIHost(api).invoke(METHOD, {"amountMsat": 500_000})
    assert result == {"feeReserveMsat": fee_reserve(500_000)}
    wallet.assert_not_called()
    wallets.assert_not_called()
    pay.assert_not_called()
    backend.assert_not_called()


@pytest.mark.anyio
async def test_reserve_grants_no_payment_access(mocker):
    api = ExtensionAPIHost(ExtensionHostAPI("demo", ["utils.basic"], user_id="alice"))
    mocker.patch(
        "lnbits.core.crud.wallets.get_wallet",
        return_value=SimpleNamespace(user="alice"),
    )
    pay = mocker.patch("lnbits.core.services.payments.pay_invoice")
    await api.invoke(METHOD, {"amountMsat": 500_000})
    result = await api.invoke(
        "wallet.pay_invoice", {"walletId": "wallet", "paymentRequest": "lnbc1demo"}
    )
    assert not result["ok"]
    assert "wallet.pay_invoice" in result["error"]
    pay.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "context,permissions",
    [
        ("user", []),
        ("user", ["wallet.pay_invoice"]),
        ("websocket-handshake", ["utils.basic"]),
    ],
)
async def test_reserve_requires_basic_permission(context, permissions):
    api = ExtensionHostAPI("demo", permissions, context=context)
    with pytest.raises(PermissionError, match="utils.basic"):
        await ExtensionAPIHost(api).invoke(METHOD, {"amountMsat": 1000})


def test_reserve_sdk():
    method = get_extension_api_method(METHOD)
    assert method.required_permission == "utils.basic"
    assert not method.require_auth
    assert method.sdk_qualified_name == "utils.feeReserve"
    generate = run_path(
        str(Path(__file__).parents[2] / "tools/codegen/extension_sdk_typescript.py")
    )["generate_typescript_sdk"]
    sdk = generate(method_ids=[METHOD, "utils.lightning.invoice_amount_msat"])
    assert "amountMsat: bigint" in sdk
    assert "feeReserveMsat: bigint" in sdk
    assert "feeReserve(input: FeeReserveRequest): Promise<FeeReserveResponse>" in sdk
    assert "return host.utils.feeReserve(input)" in sdk
    assert 'return host["utils-lightning"].invoiceAmountMsat(input)' in sdk

    # Exercise the generated wrapper even on Node versions without TypeScript.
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
        const sdk = createExtensionSdk({utils: {
          feeReserve: ({amountMsat}) => ({feeReserveMsat: amountMsat})
        }})
        const max = (1n << 64n) - 1n
        for (const amountMsat of [0n, max]) {
          const result = await sdk.utils.feeReserve({amountMsat})
          assert.equal(result.feeReserveMsat, amountMsat)
        }
        for (const amountMsat of [-1n, max + 1n, 123, "123"]) {
          await assert.rejects(sdk.utils.feeReserve({amountMsat}))
        }
        """,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.anyio
async def test_reserve_component_import(host, settings, monkeypatch):
    monkeypatch.setattr(settings, "lnbits_reserve_fee_percent", 75.0)
    loop = asyncio.get_running_loop()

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
              (import "lnbits:extension/utils" (instance $utils
                (type $in (record (field "amount-msat" u64)))
                (export "fee-reserve-request" (type $request (eq $in)))
                (type $out (record (field "fee-reserve-msat" u64)))
                (export "fee-reserve-response" (type $response (eq $out)))
                (export "fee-reserve" (func (param "request" $request)
                  (result $response)))))
              (alias export $utils "fee-reserve" (func $reserve))
              (core func $reserve (canon lower (func $reserve)))
              (core module $guest
                (import "utils" "reserve" (func $reserve (param i64) (result i64)))
                (func (export "call") (result i64) i64.const -1 call $reserve))
              (core instance $guest (instantiate $guest
                (with "utils" (instance (export "reserve" (func $reserve))))))
              (func (export "call") (result u64)
                (canon lift (core func $guest "call"))))""",
        )
        instance = linker.instantiate(store, compiled)
        call = instance.get_func(store, "call")
        assert call
        result = call(store)
        call.post_return(store)
        return result

    assert await asyncio.to_thread(call_import) == fee_reserve(MAX_U64)
