from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from lnbits.core.crud.payments import create_payment, update_payment
from lnbits.core.crud.wallets import create_wallet, update_wallet
from lnbits.core.models import CreatePayment, PaymentState
from lnbits.core.models.wallets import (
    WalletPermission,
    WalletSharePermission,
    WalletShareStatus,
    WalletType,
)
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.models import ListPaymentsRequest
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost

METHOD = "wallet.list_payments"
READ = "wallet.payments.read"
START = 1_700_000_000


@pytest.fixture
async def history(app, from_user):
    wallet = await create_wallet(user_id=from_user.id)
    api = ExtensionHostAPI("demo", [READ], user_id=wallet.user)
    return ExtensionAPIHost(api), wallet


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("context", "user_id"),
    [
        ("user", None),
        ("public", "alice"),
        ("admin", None),
        ("event", "alice"),
        ("schedule", None),
        ("websocket", None),
        ("websocket-handshake", None),
    ],
)
async def test_history_denies_public_event_and_shared_contexts(context, user_id):
    api = ExtensionHostAPI(
        "demo", [READ], context=context, user_id=user_id, owner_id="owner"
    )
    with pytest.raises(PermissionError):
        await ExtensionAPIHost(api).invoke(METHOD, {"wallet_id": "wallet"})


@pytest.mark.anyio
@pytest.mark.parametrize("context", ["user", "schedule", "websocket"])
async def test_history_exposes_only_stored_summary(history, context, mocker):
    api, wallet = history
    api.api.context = context
    payment = await _payment(wallet.id, amount=-12_345, status=PaymentState.PENDING)
    backend = mocker.patch("lnbits.core.services.payments.get_funding_source")
    refresh = mocker.patch("lnbits.core.services.payments.update_pending_payment")
    assert await api.invoke("listPayments", {"walletId": wallet.id}) == {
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
    refresh.assert_not_awaited()
    backend.assert_not_called()


@pytest.mark.anyio
async def test_history_scopes_rows_and_checks_permission(history, to_user):
    api, wallet = history
    other = await create_wallet(user_id=wallet.user)
    await _payment(other.id)
    foreign = await create_wallet(user_id=to_user.id)
    assert await api.invoke(METHOD, {"wallet_id": wallet.id}) == {
        "items": [],
        "nextCursor": None,
    }
    for wallet_id in (foreign.id, uuid4().hex):
        with pytest.raises(PermissionError):
            await api.invoke(METHOD, {"wallet_id": wallet_id})
    api.api.permissions = {"wallet.payments.watch", "wallet.balance.read"}
    with pytest.raises(PermissionError, match=READ):
        await api.invoke(METHOD, {"wallet_id": wallet.id})


@pytest.mark.anyio
async def test_history_rechecks_shared_wallet_view_rights(history, to_user):
    api, wallet = history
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
    page = await api.invoke(METHOD, {"wallet_id": shared.id})
    assert [item["paymentHash"] for item in page["items"]] == [payment.payment_hash]
    with pytest.raises(PermissionError):
        await api.invoke(METHOD, {"wallet_id": source.id})
    share.permissions = [WalletPermission.RECEIVE_PAYMENTS]
    await update_wallet(source)
    with pytest.raises(PermissionError):
        await api.invoke(METHOD, {"wallet_id": shared.id})


@pytest.mark.anyio
async def test_history_paginates_simultaneous_payments(history):
    api, wallet = history
    payments = [await _payment(wallet.id) for _ in range(3)]
    payload = {"wallet_id": wallet.id, "limit": 2}
    first = await api.invoke(METHOD, payload)
    assert first == await api.invoke(METHOD, payload)
    assert len(first["items"]) == 2
    second = await api.invoke(METHOD, {**payload, "cursor": first["nextCursor"]})
    assert second["nextCursor"] is None
    assert [p["paymentHash"] for p in first["items"] + second["items"]] == [
        p.payment_hash for p in sorted(payments, key=lambda p: p.checking_id)
    ]


@pytest.mark.anyio
async def test_history_filters_and_limits(history):
    api, wallet = history
    incoming = await _payment(wallet.id)
    outgoing = await _payment(
        wallet.id, offset=1, amount=-90, status=PaymentState.PENDING
    )
    failed = await _payment(
        wallet.id, offset=2, status=PaymentState.FAILED, tag="other"
    )

    async def hashes(**filters):
        page = await api.invoke("list-payments", {"wallet-id": wallet.id, **filters})
        return {item["paymentHash"] for item in page["items"]}

    assert await hashes(direction="incoming") == {
        incoming.payment_hash,
        failed.payment_hash,
    }
    assert await hashes(direction="outgoing", status="pending", tag="demo") == {
        outgoing.payment_hash
    }
    assert await hashes(status="success") == {incoming.payment_hash}
    assert await hashes(status="failed") == {failed.payment_hash}
    assert await hashes(tag="other") == {failed.payment_hash}
    assert await hashes(tag="%") == set()
    assert await hashes(**{"from": START + 1, "to": START + 2}) == {
        outgoing.payment_hash
    }
    assert await hashes(to=START) == set()
    for _ in range(18):
        await _payment(wallet.id)
    assert len(await hashes(limit=None, direction=None)) == 20
    assert len(await hashes(limit=100, direction="both")) == 21
    api.api.runtime_limits["wasm_runtime_max_response_bytes"] = 100
    with pytest.raises(ValueError, match="response limit"):
        await hashes()


@pytest.mark.parametrize(
    "change",
    [
        {"wallet_id": ""},
        {"limit": 0},
        {"limit": 101},
        {"cursor": "-1"},
        {"from": 2, "to": 1},
        {"status": "paid"},
        {"preimage": "x"},
    ],
)
def test_history_validates_request(change):
    with pytest.raises(ValidationError):
        ListPaymentsRequest.model_validate({"wallet_id": "wallet", **change})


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
