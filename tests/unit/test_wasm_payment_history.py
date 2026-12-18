from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from lnbits.core.crud.extensions import (
    create_installed_extension,
    create_user_extension,
    delete_installed_extension,
    update_installed_extension,
    update_user_extension,
)
from lnbits.core.crud.payments import create_payment, get_payment, update_payment
from lnbits.core.crud.wallets import create_wallet, update_wallet
from lnbits.core.models import CreatePayment, PaymentState
from lnbits.core.models.extensions import (
    ExtensionPermission,
    ExtensionWalletPaymentsGrantRequest,
    UserExtension,
)
from lnbits.core.models.users import AccountId
from lnbits.core.models.wallets import (
    WalletPermission,
    WalletSharePermission,
    WalletShareStatus,
    WalletType,
)
from lnbits.core.services import extensions as invocations
from lnbits.core.views.extension_api import api_grant_wallet_payments_read_permission
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.models import ListPaymentsRequest
from lnbits.core.wasm_ext.api.registry import get_extension_api_method
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from tests.helpers import make_installable_extension

METHOD = "wallet.list_payments"
READ = "wallet.payments.read"
START = 1_700_000_000


@pytest.fixture
async def history(app, settings, from_user):
    settings.lnbits_extensions_deactivate_all = False
    wallet = await create_wallet(user_id=from_user.id)
    installed = make_installable_extension(f"history_{uuid4().hex[:8]}")
    installed.permissions = [ExtensionPermission(id=READ)]
    await create_installed_extension(installed)
    grant = ExtensionWalletPaymentsGrantRequest(wallet_id=wallet.id).to_grant()
    entry = UserExtension(
        user=wallet.user,
        extension=installed.id,
        active=True,
        permissions={READ: [grant.model_dump()]},
    )
    await create_user_extension(entry)
    api = ExtensionAPIHost(
        ExtensionHostAPI(installed.id, installed.permissions, user_id=wallet.user)
    )
    try:
        yield api, wallet, entry, installed
    finally:
        await delete_installed_extension(ext_id=installed.id)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("context", "user_id"),
    [
        ("user", None),
        ("public", "alice"),
        ("admin", None),
        ("event", None),
        ("event", "alice"),
        ("schedule", None),
        ("websocket", None),
        ("websocket-handshake", None),
    ],
)
async def test_history_denies_public_event_and_shared_contexts(context, user_id):
    api = ExtensionAPIHost(
        ExtensionHostAPI(
            "demo", [READ], context=context, user_id=user_id, owner_id="owner"
        )
    )
    with pytest.raises(PermissionError):
        await api.invoke(METHOD, {"wallet_id": "wallet"})


@pytest.mark.anyio
@pytest.mark.parametrize("context", ["user", "schedule", "websocket"])
async def test_history_exposes_only_stored_summary(history, context, mocker):
    api, wallet, _, _ = history
    api.api.context = context
    payment = await _payment(wallet.id, amount=-12_345, status=PaymentState.PENDING)
    backend = mocker.patch("lnbits.core.services.payments.get_funding_source")
    refresh = mocker.patch("lnbits.core.services.payments.update_pending_payment")
    wallet.lightning_address = None
    await update_wallet(wallet)
    write = mocker.patch("lnbits.core.crud.wallets.update_wallet")
    result = await api.invoke("listPayments", {"walletId": wallet.id})
    assert result == {
        "items": [
            {
                "paymentHash": payment.payment_hash,
                "amountMsat": -12_345,
                "feeMsat": 31,
                "status": "pending",
                "timestamp": START,
                "memo": "Test payment",
                "tag": "demo",
            }
        ],
        "nextCursor": None,
    }
    assert (await get_payment(payment.checking_id)).pending
    write.assert_not_awaited()
    refresh.assert_not_awaited()
    backend.assert_not_called()


@pytest.mark.anyio
async def test_history_rechecks_extension_and_user_access(history):
    api, wallet, entry, installed = history
    payload = {"wallet_id": wallet.id}
    other = ExtensionAPIHost(
        ExtensionHostAPI(
            installed.id,
            ["wallet.payments.watch", "wallet.payments.refresh", "wallet.list"],
            user_id=entry.user,
        )
    )
    with pytest.raises(PermissionError, match=READ):
        await other.invoke(METHOD, payload)

    for permissions in (
        {},
        {READ: [{}]},
        {READ: [{"id": "g", "wallet_id": wallet.id, "enabled": False}]},
    ):
        await update_user_extension(
            entry.model_copy(update={"permissions": permissions})
        )
        with pytest.raises(PermissionError):
            await api.invoke(METHOD, payload)
    await update_user_extension(entry.model_copy(update={"active": False}))
    with pytest.raises(PermissionError):
        await api.invoke(METHOD, payload)
    await update_user_extension(entry)
    installed.permissions = []
    await update_installed_extension(installed)
    with pytest.raises(PermissionError):
        await api.invoke(METHOD, payload)


@pytest.mark.anyio
async def test_history_scopes_grant_and_rows_to_one_wallet(history, to_user):
    api, wallet, entry, _ = history
    other = await create_wallet(user_id=entry.user)
    await _payment(other.id)
    foreign = await create_wallet(user_id=to_user.id)
    await _payment(foreign.id)
    assert await api.invoke(METHOD, {"wallet_id": wallet.id}) == {
        "items": [],
        "nextCursor": None,
    }
    with pytest.raises(PermissionError):
        await api.invoke(METHOD, {"wallet_id": other.id})
    for wallet_id in (foreign.id, uuid4().hex):
        entry.permissions[READ] = [{"id": "stale", "wallet_id": wallet_id}]
        await update_user_extension(entry)
        with pytest.raises(PermissionError):
            await api.invoke(METHOD, {"wallet_id": wallet_id})


@pytest.mark.anyio
async def test_history_rechecks_shared_wallet_view_rights(history, to_user):
    api, wallet, entry, _ = history
    source = await create_wallet(user_id=to_user.id)
    payment = await _payment(source.id)
    shared = await create_wallet(
        user_id=wallet.user,
        wallet_type=WalletType.LIGHTNING_SHARED,
        shared_wallet_id=source.id,
    )
    share = WalletSharePermission(
        username="alice",
        shared_with_wallet_id=shared.id,
        status=WalletShareStatus.APPROVED,
        permissions=[WalletPermission.VIEW_PAYMENTS],
    )
    source.extra.shared_with = [share]
    await update_wallet(source)
    grant = ExtensionWalletPaymentsGrantRequest(wallet_id=shared.id)
    user = AccountId(id=entry.user)
    await api_grant_wallet_payments_read_permission(entry.extension, grant, user)
    page = await api.invoke(METHOD, {"wallet_id": shared.id})
    assert [item["paymentHash"] for item in page["items"]] == [payment.payment_hash]
    with pytest.raises(PermissionError):
        await api.invoke(METHOD, {"wallet_id": source.id})
    share.permissions = [WalletPermission.RECEIVE_PAYMENTS]
    await update_wallet(source)
    with pytest.raises(PermissionError):
        await api.invoke(METHOD, {"wallet_id": shared.id})
    with pytest.raises(HTTPException) as exc:
        await api_grant_wallet_payments_read_permission(entry.extension, grant, user)
    assert exc.value.status_code == 403


@pytest.mark.anyio
async def test_history_keyset_with_ties_fractional_times_and_newer_insert(history):
    api, wallet, _, _ = history
    payments = [
        await _payment(wallet.id, offset=offset)
        for offset in (0, 0.123456, 0.123456, 0.123456, 0.999999, 1)
    ]
    # A hash can occur more than once. Only checking_id is unique per wallet.
    payments[2].payment_hash = payments[1].payment_hash
    payments[2].memo = "other payment"
    await update_payment(payments[2])
    expected = sorted(payments, key=lambda p: (p.time, p.checking_id), reverse=True)
    request = {"wallet_id": wallet.id, "limit": 1}
    page = await api.invoke(METHOD, request)
    assert page == await api.invoke(METHOD, request)
    assert expected[0].checking_id not in str(page)
    await _payment(wallet.id, offset=2)
    for index, payment in enumerate(expected):
        if index:
            assert page["nextCursor"]
            page = await api.invoke(METHOD, {**request, "cursor": page["nextCursor"]})
        (item,) = page["items"]
        assert (item["paymentHash"], item["memo"]) == (
            payment.payment_hash,
            payment.memo,
        )
    assert page["nextCursor"] is None


@pytest.mark.anyio
async def test_history_rejects_invalid_or_reused_cursors(history):
    api, wallet, entry, _ = history
    await _payment(wallet.id)
    await _payment(wallet.id)
    page = await api.invoke(METHOD, {"wallet_id": wallet.id, "limit": 1})
    cursor = page["nextCursor"]
    other = await create_wallet(user_id=entry.user)
    entry.permissions[READ].append({"id": "other", "wallet_id": other.id})
    await update_user_extension(entry)
    for change in (
        {"cursor": "not valid"},
        {"cursor": ("A" if cursor[0] != "A" else "B") + cursor[1:]},
        {"wallet_id": other.id},
        {"status": "pending"},
    ):
        with pytest.raises(ValueError, match="Invalid payment history cursor"):
            await api.invoke(
                METHOD, {"wallet_id": wallet.id, "cursor": cursor, **change}
            )


@pytest.mark.anyio
async def test_history_filters_and_limits(history):
    api, wallet, _, _ = history
    incoming = await _payment(wallet.id)
    outgoing = await _payment(
        wallet.id, offset=1, amount=-90, status=PaymentState.FAILED
    )
    pending = await _payment(
        wallet.id, offset=2, status=PaymentState.PENDING, tag="other"
    )

    async def hashes(**filters):
        page = await api.invoke("list-payments", {"wallet-id": wallet.id, **filters})
        return [item["paymentHash"] for item in page["items"]]

    assert await hashes(direction="incoming") == [
        pending.payment_hash,
        incoming.payment_hash,
    ]
    assert await hashes(direction="outgoing", status="failed", tag="demo") == [
        outgoing.payment_hash
    ]
    assert await hashes(status="success") == [incoming.payment_hash]
    assert await hashes(status="pending") == [pending.payment_hash]
    assert await hashes(tag="demo") == [outgoing.payment_hash, incoming.payment_hash]
    assert await hashes(tag="%") == []
    assert await hashes(**{"from": START + 1, "to": START + 2}) == [
        outgoing.payment_hash
    ]
    assert await hashes(to=START) == []
    assert await hashes(**{"from": START + 3}) == []
    for index in range(18):
        await _payment(wallet.id, offset=index + 3)
    assert len(await hashes(limit=None, direction=None)) == 20
    assert len(await hashes(limit=100, direction="both")) == 21
    api.api.runtime_limits["wasm_runtime_max_response_bytes"] = 100
    with pytest.raises(ValueError, match="response limit"):
        await hashes()


@pytest.mark.anyio
async def test_history_counts_wallet_calls_and_rejects_stopped_invocation(history):
    api, wallet, entry, _ = history
    limits = invocations.wasm_runtime_limit_defaults()
    limits["wasm_runtime_max_wallet_calls"] = 1
    invocation = await invocations.start_wasm_invocation(
        extension_id=entry.extension,
        export_name="history",
        user_id=wallet.user,
        runtime_limits=limits,
    )
    api.api.invocation_id = invocation.id
    try:
        await api.invoke(METHOD, {"wallet_id": wallet.id})
        with pytest.raises(ValueError, match="wallet host call limit"):
            await api.invoke(METHOD, {"wallet_id": wallet.id})
    finally:
        await invocations.finish_wasm_invocation(invocation.id, status="completed")
    with pytest.raises(PermissionError, match="stopped"):
        await api.invoke(METHOD, {"wallet_id": wallet.id})


@pytest.mark.anyio
async def test_history_hides_query_parameters_on_database_error(history, mocker):
    api, wallet, _, _ = history
    mocker.patch(
        "lnbits.core.wasm_ext.api.payment_history.get_wallet_payment_history",
        side_effect=SQLAlchemyError("private checking ID"),
    )
    with pytest.raises(RuntimeError, match=r"^Unable to read payment history\.$"):
        await api.invoke(METHOD, {"wallet_id": wallet.id})


@pytest.mark.parametrize(
    "change",
    [
        {"wallet_id": ""},
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"limit": 1.5},
        {"from": 2, "to": 1},
        {"from": -1},
        {"direction": "all"},
        {"status": "paid"},
        {"cursor": ""},
        {"tag": "x" * 257},
        {"preimage": None},
    ],
)
def test_history_validates_request(change):
    with pytest.raises(ValidationError):
        ListPaymentsRequest.model_validate({"wallet_id": "wallet", **change})


def test_history_sdk_and_host_contract():
    method = get_extension_api_method(METHOD)
    assert method.require_auth and method.required_permission == READ
    assert method.sdk_qualified_name == "wallet.listPayments"
    codegen = run_path(
        str(
            Path(__file__).resolve().parents[2]
            / "tools/codegen/extension_sdk_typescript.py"
        )
    )
    sdk = codegen["generate_typescript_sdk"](method_ids=[METHOD])
    assert (
        "listPayments(input: ListPaymentsRequest): Promise<ListPaymentsResponse>" in sdk
    )
    assert "return host.host.listPayments(input)" in sdk
    assert "from?: number | null" in sdk
    assert "items: WalletPaymentSummary[]" in sdk
    assert "amountMsat: bigint" in sdk
    assert "feeMsat: bigint" in sdk


async def _payment(
    wallet_id, *, amount=123, offset: float = 0, status=PaymentState.SUCCESS, tag="demo"
):
    payment = await create_payment(
        "private_" + uuid4().hex,
        CreatePayment(
            wallet_id=wallet_id,
            payment_hash=uuid4().hex + uuid4().hex,
            amount_msat=amount,
            fee=31,
            memo="Test payment",
            preimage="private-preimage",
            bolt11="private-invoice",
            webhook="https://example.org/private",
            extra={"tag": tag, "private": "metadata"},
        ),
        status=status,
    )
    payment.time = datetime.fromtimestamp(START + offset, UTC)
    return await update_payment(payment)
