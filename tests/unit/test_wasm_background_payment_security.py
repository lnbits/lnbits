from types import SimpleNamespace

import pytest
from bolt11 import decode

from lnbits.core.models.wallets import Wallet, WalletPermission, WalletType
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.models import PayInvoiceRequest, PayLnurlRequest
from lnbits.helpers import sha256s
from lnbits.wallets.fake import FakeWallet


async def _payment_setup(mocker, method, context, owner, policy):
    wallet = Wallet(
        id="alice-wallet", user="alice", name="Alice", adminkey="unused", inkey="unused"
    )
    mocker.patch(
        "lnbits.core.crud.wallets.get_wallet", mocker.AsyncMock(return_value=wallet)
    )
    grant_lookup = mocker.patch(
        "lnbits.core.wasm_ext.api.background_payments.get_user_extension",
        mocker.AsyncMock(
            return_value=SimpleNamespace(
                active=True,
                permissions={
                    "wallet.pay_invoice_background": [
                        {
                            "id": "alice-grant",
                            "wallet_id": wallet.id,
                            "enabled": True,
                            "max_amount": 21,
                            "destination_policy": policy,
                        }
                    ]
                },
            )
        ),
    )
    invoice = await FakeWallet().create_invoice(21)
    payment_request = invoice.payment_request
    assert payment_request
    fetch = mocker.patch(
        "lnbits.core.services.lnurl.fetch_lnurl_pay_request",
        mocker.AsyncMock(
            return_value=(
                SimpleNamespace(),
                SimpleNamespace(pr=payment_request, successAction=None),
            )
        ),
    )
    pay = mocker.patch(
        "lnbits.core.services.payments.pay_invoice",
        mocker.AsyncMock(
            return_value=SimpleNamespace(
                checking_id="checking-id",
                payment_hash="payment-hash",
                status="success",
                amount=-21_000,
                fee=0,
                pending=False,
                success=True,
            )
        ),
    )
    api = ExtensionHostAPI(
        "game",
        ["wallet.pay_invoice_background", "wallet.pay_invoice"],
        context=context,
        owner_id=sha256s(owner) if owner else None,
        user_id=owner if context != "event" else None,
    )

    async def invoke():
        if method == "invoice":
            return await api.wallet_pay_invoice(
                PayInvoiceRequest(
                    wallet_id=wallet.id,
                    payment_request=payment_request,
                    max_sat=21,
                    description="Payout",
                )
            )
        return await api.wallet_pay_lnurl(
            PayLnurlRequest(
                wallet_id=wallet.id,
                lnurl="winner@example.com",
                amount=21,
                currency="sat",
                comment=None,
                description="Payout",
                max_sat=21,
                fetch_only=method == "lnurl_fetch",
            )
        )

    return SimpleNamespace(
        invoke=invoke,
        wallet=wallet,
        grant=grant_lookup,
        fetch=fetch,
        pay=pay,
        invoice=payment_request,
        lookup=mocker.patch(
            "lnbits.core.wasm_ext.api.background_payments.check_internal",
            return_value=None,
        ),
        get_wallet=mocker.patch(
            "lnbits.core.wasm_ext.api.background_payments.get_wallet", return_value=None
        ),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["invoice", "lnurl", "lnurl_fetch"])
@pytest.mark.parametrize("context", ["event", "schedule", "user", "websocket"])
@pytest.mark.parametrize("owner", ["alice", "bob", None])
async def test_background_payment_requires_invocation_wallet_owner(
    mocker, method, context, owner
):
    case = await _payment_setup(mocker, method, context, owner, "external_allowed")
    if owner != "alice":
        with pytest.raises(PermissionError):
            await case.invoke()
        case.grant.assert_not_awaited()
        case.fetch.assert_not_awaited()
        case.pay.assert_not_awaited()
    else:
        response = await case.invoke()
        assert response.ok
        if context == "user":
            case.grant.assert_not_awaited()
        else:
            case.grant.assert_awaited_once_with("alice", "game")
        if method == "lnurl_fetch":
            case.pay.assert_not_awaited()
        else:
            case.pay.assert_awaited_once()
            assert case.pay.await_args.kwargs["wallet_id"] == case.wallet.id


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["invoice", "lnurl"])
@pytest.mark.parametrize("context", ["event", "schedule", "websocket"])
@pytest.mark.parametrize("policy", ["own_wallets_only", "external_allowed"])
@pytest.mark.parametrize("alias", [False, True])
async def test_background_payment_rejects_same_wallet(
    mocker, method, context, policy, alias
):
    case = await _payment_setup(mocker, method, context, "alice", policy)
    destination = case.wallet
    if alias:
        destination = case.wallet.model_copy(
            update={
                "id": "shared",
                "user": "bob",
                "wallet_type": WalletType.LIGHTNING_SHARED.value,
                "shared_wallet_id": case.wallet.id,
                "share_permissions": [WalletPermission.RECEIVE_PAYMENTS],
            }
        )
    case.lookup.return_value = SimpleNamespace(wallet_id=destination.id)
    case.get_wallet.return_value = destination

    response = await case.invoke()

    assert not response.ok
    assert response.error == "Background payments to the same wallet are not allowed."
    case.lookup.assert_awaited_once_with(decode(case.invoice).payment_hash)
    if alias:
        case.get_wallet.assert_awaited_once_with(destination.id)
    else:
        case.get_wallet.assert_not_awaited()
    if method == "lnurl":
        case.fetch.assert_awaited_once()
    case.pay.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("policy", ["own_wallets_only", "external_allowed"])
@pytest.mark.parametrize(
    "destination", ["alice", "bob", "external", "missing", "error", "wallet_error"]
)
async def test_background_destination_policy(mocker, policy, destination):
    case = await _payment_setup(mocker, "invoice", "event", "alice", policy)
    if destination == "error":
        case.lookup.side_effect = RuntimeError("private details")
    elif destination != "external":
        case.lookup.return_value = SimpleNamespace(wallet_id="other")
        if destination == "wallet_error":
            case.get_wallet.side_effect = ValueError("private details")
        elif destination != "missing":
            case.get_wallet.return_value = case.wallet.model_copy(
                update={"id": "other", "user": destination}
            )

    response = await case.invoke()

    if destination == "alice" or (
        policy == "external_allowed" and destination in {"bob", "external"}
    ):
        assert response.ok
        case.pay.assert_awaited_once()
    else:
        assert not response.ok
        assert response.error in {
            "Background payment destination not allowed.",
            "Could not validate background payment destination.",
        }
        case.pay.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "method,context", [("lnurl_fetch", "event"), ("invoice", "user"), ("lnurl", "user")]
)
@pytest.mark.parametrize("policy", ["own_wallets_only", "external_allowed"])
async def test_same_wallet_fetch_and_interactive_payment(
    mocker, method, context, policy
):
    case = await _payment_setup(mocker, method, context, "alice", policy)
    case.lookup.return_value = SimpleNamespace(wallet_id=case.wallet.id)
    response = await case.invoke()
    assert response.ok
    if method == "lnurl_fetch":
        case.grant.assert_awaited_once()
        assert response.payment_request == case.invoice
        case.pay.assert_not_called()
    else:
        case.lookup.assert_not_awaited()
        case.grant.assert_not_awaited()
        case.pay.assert_awaited_once()
