import asyncio

import pytest
from pydantic import ValidationError

from lnbits.core.crud.payments import get_payments, update_payment
from lnbits.core.crud.wallets import create_wallet, delete_wallet, get_wallet
from lnbits.core.models.extensions import ExtensionPermission
from lnbits.core.models.wallets import WalletType
from lnbits.core.services import create_user_account
from lnbits.core.services.extensions import (
    finish_wasm_invocation,
    get_current_wasm_invocations,
    start_wasm_invocation,
    stop_wasm_invocation,
)
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.permissions import validate_extension_permissions
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost

pytestmark = pytest.mark.anyio
PERMISSION = "wallet.cash_settlement"
METHOD = "wallet.record_cash_payment"


@pytest.fixture
async def fiat(app):
    owner = await create_user_account()
    return await create_wallet(
        user_id=owner.id, wallet_type=WalletType.FIAT, currency="EUR"
    )


async def record(
    wallet,
    *,
    user=True,
    context="user",
    trigger="http",
    method="POST",
    permission=PERMISSION,
    **changes,
):
    user_id = wallet.user if user else None
    invocation = await start_wasm_invocation(
        extension_id="demo",
        export_name="cash",
        trigger_type=trigger,
        user_id=user_id,
        method=method,
    )
    try:
        api = ExtensionHostAPI(
            "demo",
            [permission],
            user_id=user_id,
            context=context,
            owner_id="owner",
            invocation_id=invocation.id,
        )
        return await ExtensionAPIHost(api).invoke(
            METHOD,
            {
                "wallet_id": wallet.id,
                "amount": 5.0,
                "currency": "EUR",
                "memo": "Coffee",
                **changes,
            },
        )
    finally:
        await finish_wasm_invocation(invocation.id, status="completed")


async def test_record_cash(fiat, mocker):
    grant = ExtensionPermission(id=PERMISSION)
    assert validate_extension_permissions("demo", [grant]) == [grant]
    mocker.patch(
        "lnbits.utils.exchange_rates.get_fiat_rate_satoshis",
        mocker.AsyncMock(return_value=1000),
    )
    notify = mocker.patch(
        "lnbits.task_manager.task_manager.internal_invoice_queue.put_nowait"
    )
    response = await record(fiat)
    (payment,) = await get_payments(wallet_id=fiat.id)
    assert response == {"paymentHash": payment.payment_hash, "status": "success"}
    assert payment.success and payment.is_internal and payment.memo == "Coffee"
    assert payment.extra["fiat_method"] == "cash"
    assert payment.extra["wallet_fiat_amount"] == 5
    assert payment.extra["wallet_fiat_currency"] == "EUR"
    current = await get_wallet(fiat.id)
    assert current and current.balance_msat == payment.amount == 5_000_000
    assert current.withdrawable_balance == 0
    notify.assert_called_once()


@pytest.mark.parametrize("stage", ["exchange_rate", "settlement"])
async def test_stop_cash_recording_rolls_back(fiat, mocker, stage):
    entered = asyncio.Event()

    async def pause(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    rate = mocker.patch(
        "lnbits.utils.exchange_rates.get_fiat_rate_satoshis", return_value=1000
    )
    if stage == "exchange_rate":
        rate.side_effect = pause
    else:
        mocker.patch(
            "lnbits.core.services.fiat_providers.update_payment", side_effect=pause
        )
    notify = mocker.patch(
        "lnbits.task_manager.task_manager.internal_invoice_queue.put_nowait"
    )

    task = asyncio.create_task(record(fiat))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        (invocation,) = get_current_wasm_invocations("demo")
        await asyncio.wait_for(stop_wasm_invocation(invocation.id), timeout=5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert not await get_payments(wallet_id=fiat.id)
    notify.assert_not_called()


@pytest.mark.parametrize(
    ("stage", "error", "committed"),
    [
        ("before_commit", asyncio.CancelledError, False),
        ("during_commit", asyncio.CancelledError, True),
        ("after_commit", asyncio.CancelledError, True),
        ("failed_commit", RuntimeError, False),
    ],
)
async def test_cash_notification_at_commit(fiat, mocker, stage, error, committed):
    mocker.patch(
        "lnbits.utils.exchange_rates.get_fiat_rate_satoshis", return_value=1000
    )
    notify = mocker.patch(
        "lnbits.task_manager.task_manager.internal_invoice_queue.put_nowait"
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def settle(*args, conn, **kwargs):
        await update_payment(*args, conn=conn, **kwargs)
        if stage == "before_commit":
            caller = asyncio.current_task()
            assert caller
            caller.cancel()
            return
        dialect = conn.conn.dialect
        commit = dialect.do_commit

        def pause_commit(connection):
            # Intercept only this transaction, leaving invocation cleanup alone.
            dialect.do_commit = commit
            if stage == "failed_commit":
                connection.rollback()
                raise RuntimeError("Cash commit failed")
            if stage == "after_commit":
                commit(connection)
            entered.set()
            connection.run_async(lambda _: release.wait())
            if stage == "during_commit":
                commit(connection)

        mocker.patch.object(dialect, "do_commit", pause_commit)

    update = mocker.patch(
        "lnbits.core.services.fiat_providers.update_payment", side_effect=settle
    )
    task = asyncio.create_task(record(fiat))
    try:
        if committed:
            await asyncio.wait_for(entered.wait(), timeout=5)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
                notify.assert_not_called()
            release.set()
        with pytest.raises(error):
            await asyncio.wait_for(task, timeout=5)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert update.call_args.kwargs["conn"].conn.closed
    if not committed:
        assert not await get_payments(wallet_id=fiat.id)
        notify.assert_not_called()
        return
    (payment,) = await get_payments(wallet_id=fiat.id)
    assert payment.success
    notify.assert_called_once()
    assert notify.call_args.args[0].payment_hash == payment.payment_hash


@pytest.mark.parametrize(
    "options",
    [
        {"permission": "wallet.create_invoice"},
        {"user": False},
        {"user": False, "context": "event"},
        {"context": "schedule", "trigger": "schedule"},
        {"context": "websocket", "trigger": "websocket"},
        {"context": "admin"},
        {"trigger": "extension"},
        {"method": "GET"},
    ],
)
async def test_cash_requires_direct_user_post_and_grant(fiat, options):
    with pytest.raises(PermissionError):
        await record(fiat, **options)
    assert not await get_payments(wallet_id=fiat.id)


async def test_cash_requires_active_owned_wallet(fiat):
    lightning = await create_wallet(user_id=fiat.user)
    recipient = await create_user_account()
    source = await create_wallet(user_id=recipient.id)
    other = await create_wallet(user_id=recipient.id, wallet_type=WalletType.FIAT)
    shared = await create_wallet(
        user_id=fiat.user,
        wallet_type=WalletType.LIGHTNING_SHARED,
        shared_wallet_id=source.id,
    )
    onchain = await create_wallet(user_id=fiat.user, wallet_type=WalletType.ONCHAIN)
    await delete_wallet(fiat.user, fiat.id)
    for wallet in (other, fiat):
        with pytest.raises(PermissionError):
            await record(fiat, wallet_id=wallet.id)
    for wallet in (shared, onchain, lightning):
        with pytest.raises(ValueError, match="Cash requires a fiat wallet"):
            await record(fiat, wallet_id=wallet.id)


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": 0},
        {"amount": -1},
        {"amount": True},
        {"amount": float("inf")},
        {"currency": "sat"},
        {"currency": "XYZ"},
        {"payment_hash": "a" * 64},
        {"status": "success"},
        {"internal": True},
    ],
)
async def test_invalid_cash_request(fiat, changes):
    with pytest.raises(ValidationError):
        await record(fiat, **changes)
    assert not await get_payments(wallet_id=fiat.id)
