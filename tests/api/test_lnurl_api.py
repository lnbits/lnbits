import json
import re
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from lnurl import (
    LnAddress,
    LnurlAuthResponse,
    LnurlErrorResponse,
    LnurlException,
    LnurlPayActionResponse,
    LnurlPayResponse,
    LnurlResponseException,
)
from lnurl.models import MessageAction
from lnurl.types import CallbackUrl, LightningInvoice
from pydantic import TypeAdapter

from lnbits.core.crud.wallets import create_wallet, get_wallet
from lnbits.core.models import Account, CreateInvoice
from lnbits.core.models.lnurl import CreateLnurlPayment, LnurlScan
from lnbits.core.models.wallets import KeyType, WalletTypeInfo
from lnbits.core.services.lightning_address import wallet_lightning_address_callback
from lnbits.core.services.payments import create_wallet_invoice
from lnbits.core.services.users import create_user_account
from lnbits.core.views.lnurl_api import (
    api_lnurlscan,
    api_lnurlscan_post,
    api_payments_pay_lnurl,
    api_perform_lnurlauth,
    lnurl_router,
)
from lnbits.settings import RedirectPath
from tests.helpers import make_lnurl_pay_response

TEST_BOLT11 = (
    "lnbc1pnsu5z3pp57getmdaxhg5kc9yh2a2qsh7cjf4gnccgkw0qenm8vsqv50w7s"
    "ygqdqj0fjhymeqv9kk7atwwscqzzsxqyz5vqsp5e2yyqcp0a3ujeesp24ya0glej"
    "srh703md8mrx0g2lyvjxy5w27ss9qxpqysgqyjreasng8a086kpkczv48er5c6l5"
    "73aym6ynrdl9nkzqnag49vt3sjjn8qdfq5cr6ha0vrdz5c5r3v4aghndly0hplmv"
    "6hjxepwp93cq398l3s"
)


@pytest.mark.anyio
async def test_wallet_lightning_address_lookup_and_callback(
    client, to_user, settings, mocker
):
    settings.lnbits_ln_address_mode = "core_first"
    wallet = await create_wallet(user_id=to_user.id, wallet_name="ln address")
    assert wallet.lightning_address

    response = await client.get(f"/.well-known/lnurlp/{wallet.lightning_address}")
    assert response.status_code == 200
    data = response.json()
    metadata = data["metadata"]
    assert data["minSendable"] == 1000
    assert data["maxSendable"] == 2_100_000_000_000_000_000
    assert data["commentAllowed"] == 799
    assert f"{wallet.lightning_address}@" in metadata
    assert "text/identifier" in metadata

    tagged_response = await client.get(
        f"/.well-known/lnurlp/{wallet.lightning_address.upper()}+Market"
    )
    assert tagged_response.status_code == 200
    tagged_data = tagged_response.json()
    tagged_metadata = json.loads(tagged_data["metadata"])
    assert ["text/tag", "market"] in tagged_metadata
    assert any(
        entry[0] == "text/identifier"
        and entry[1].startswith(f"{wallet.lightning_address}+market@")
        for entry in tagged_metadata
    )

    create_invoice_mock = mocker.patch(
        "lnbits.core.services.lightning_address.create_invoice",
        mocker.AsyncMock(return_value=SimpleNamespace(bolt11=TEST_BOLT11)),
    )
    callback = tagged_data["callback"].split("testserver")[-1]
    callback_response = await client.get(f"{callback}?amount=21000&comment=hello")
    assert callback_response.status_code == 200
    assert callback_response.json()["pr"] == TEST_BOLT11
    create_invoice_mock.assert_awaited_once()
    kwargs = create_invoice_mock.await_args.kwargs
    assert kwargs["wallet_id"] == wallet.id
    assert kwargs["amount"] == 21
    assert kwargs["extra"]["tag"] == "wallet_lightning_address"
    assert kwargs["extra"]["comment"] == "hello"
    assert kwargs["extra"]["lnaddress"].startswith(f"{wallet.lightning_address}+")
    assert kwargs["extra"]["lnaddress_tag"] == "market"


@pytest.mark.anyio
async def test_core_first_lightning_address_extension_fallback(settings, mocker):
    settings.lnbits_ln_address_mode = "core_first"
    settings.lnbits_ln_address_extension = "lnurlp"
    settings.lnbits_extensions_redirects = [
        RedirectPath(
            ext_id="lnurlp",
            from_path="/.well-known/lnurlp",
            redirect_to_path="/api/v1/well-known",
        )
    ]
    mocker.patch(
        "lnbits.core.services.lightning_address.get_wallet_id_by_ln_address",
        side_effect={"shared": "wallet-id"}.get,
    )
    app = FastAPI()
    app.include_router(lnurl_router)
    pay_link = make_lnurl_pay_response()

    @app.get("/lnurlp/api/v1/well-known/paylink")
    @app.get("/lnurlp/api/v1/well-known/alice+shop")
    @app.get("/lnurlp/api/v1/well-known/shared")
    async def extension_lookup():
        return pay_link

    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://example.com"
    ) as client:
        extension = await client.get("/.well-known/lnurlp/paylink")
        assert extension.json()["callback"] == str(pay_link.callback)

        tagged = await client.get("/.well-known/lnurlp/Alice+Shop")
        assert tagged.json()["callback"] == str(pay_link.callback)

        shared = await client.get("/.well-known/lnurlp/shared")
        assert (
            shared.json()["callback"]
            == "https://example.com/api/v1/lnurl/wallet/shared/cb"
        )

        missing = await client.get("/.well-known/lnurlp/missing")
        assert missing.json()["reason"] == "Lightning address not found."

        settings.lnbits_ln_address_extension = ""
        for mode in ("core_first", "extension_first"):
            settings.lnbits_ln_address_mode = mode
            shared = await client.get("/.well-known/lnurlp/shared")
            assert shared.json()["callback"].endswith("/wallet/shared/cb")
            missing = await client.get("/.well-known/lnurlp/paylink")
            assert missing.json()["reason"] == "Lightning address not found."
        settings.lnbits_ln_address_mode = "extension_only"
        response = await client.get("/.well-known/lnurlp/shared")
        assert response.json()["reason"] == "No Lightning address extension selected."


@pytest.mark.anyio
async def test_wallet_lightning_address_generation_settings(to_user, settings):
    settings.lnbits_ln_address_mode = "core_first"
    wallet = await create_wallet(user_id=to_user.id)
    assert wallet.lightning_address
    assert re.fullmatch(r"[a-z]+[a-z]+[0-9]", wallet.lightning_address)

    settings.lnbits_ln_address_mode = "extension_only"
    disabled_wallet = await create_wallet(user_id=to_user.id)
    assert disabled_wallet.lightning_address is None

    settings.lnbits_ln_address_mode = "core_first"
    backfilled = await get_wallet(disabled_wallet.id)
    assert backfilled
    assert backfilled.lightning_address


@pytest.mark.anyio
async def test_wallet_lightning_address_callback_validates_comment(
    to_user, settings, mocker
):
    settings.lnbits_ln_address_mode = "core_first"
    wallet = await create_wallet(user_id=to_user.id)
    assert wallet.lightning_address
    request = mocker.Mock()
    request.url.netloc = "example.com"
    request.query_params.get.return_value = "x" * 800

    result = await wallet_lightning_address_callback(
        wallet.lightning_address, request, amount=1000
    )
    assert isinstance(result, LnurlErrorResponse)
    assert "can only accept 799" in result.reason


@pytest.mark.anyio
async def test_lnurl_api_scan_routes_validate_and_forward(mocker):
    pay_response = make_lnurl_pay_response()
    mocker.patch(
        "lnbits.core.views.lnurl_api.lnurl_handle",
        mocker.AsyncMock(return_value=pay_response),
    )

    scanned = await api_lnurlscan("lnurl1example")
    assert isinstance(scanned, LnurlPayResponse)
    assert scanned.callback == pay_response.callback

    scanned_post = await api_lnurlscan_post(
        scan=LnurlScan(lnurl=LnAddress("alice@example.com"))
    )
    assert isinstance(scanned_post, LnurlPayResponse)
    assert scanned_post.callback == pay_response.callback

    mocker.patch(
        "lnbits.core.views.lnurl_api.lnurl_handle",
        mocker.AsyncMock(return_value=LnurlErrorResponse(reason="blocked callback")),
    )
    with pytest.raises(HTTPException, match="blocked callback"):
        await api_lnurlscan("lnurl1blocked")

    mocker.patch(
        "lnbits.core.views.lnurl_api.lnurl_handle",
        mocker.AsyncMock(side_effect=LnurlException("invalid lnurl")),
    )
    with pytest.raises(HTTPException, match="invalid lnurl"):
        await api_lnurlscan("lnurl1invalid")


@pytest.mark.anyio
async def test_lnurl_api_scan_post_accepts_mixed_case_lightning_address(
    client, inkey_headers_from, mocker
):
    pay_response = make_lnurl_pay_response()
    handle = mocker.patch(
        "lnbits.core.views.lnurl_api.lnurl_handle",
        mocker.AsyncMock(return_value=pay_response),
    )

    response = await client.post(
        "/api/v1/lnurlscan",
        json={"lnurl": "SoapMiner@Primal.net"},
        headers=inkey_headers_from,
    )

    assert response.status_code == 200, response.text
    assert handle.await_args.args[0] == "soapminer@primal.net"

    payment = CreateLnurlPayment.model_validate(
        {"lnurl": "SoapMiner@Primal.net", "amount": 1000}
    )
    assert payment.lnurl == "soapminer@primal.net"
    assert isinstance(payment.lnurl, LnAddress)
    assert str(payment.lnurl.url) == "https://primal.net/.well-known/lnurlp/soapminer"


@pytest.mark.anyio
async def test_lnurl_api_auth_and_pay_flow(mocker):
    user = await create_user_account(
        Account(
            id=uuid4().hex,
            username=f"user_{uuid4().hex[:8]}",
            email=f"user_{uuid4().hex[:8]}@lnbits.com",
        )
    )
    wallet = user.wallets[0]
    wallet_info = WalletTypeInfo(key_type=KeyType.admin, wallet=wallet)
    pay_response = make_lnurl_pay_response()
    payment = await create_wallet_invoice(
        wallet.id, CreateInvoice(out=False, amount=21, memo="lnurl")
    )

    auth_response = LnurlAuthResponse(
        callback=TypeAdapter(CallbackUrl).validate_python("https://example.com/auth"),
        k1="k1-value",
    )
    mocker.patch(
        "lnbits.core.views.lnurl_api.lnurlauth",
        mocker.AsyncMock(return_value=auth_response),
    )
    authenticated = await api_perform_lnurlauth(auth_response, wallet_info)
    assert isinstance(authenticated, LnurlAuthResponse)
    assert authenticated.k1 == "k1-value"

    mocker.patch(
        "lnbits.core.views.lnurl_api.lnurlauth",
        mocker.AsyncMock(side_effect=LnurlResponseException("denied")),
    )
    with pytest.raises(HTTPException, match="denied"):
        await api_perform_lnurlauth(auth_response, wallet_info)

    action_response = LnurlPayActionResponse(
        pr=cast(LightningInvoice, LightningInvoice(TEST_BOLT11)),
        disposable=False,
        successAction=TypeAdapter(MessageAction).validate_python({"message": "paid"}),
    )
    fetch_mock = mocker.patch(
        "lnbits.core.views.lnurl_api.fetch_lnurl_pay_request",
        mocker.AsyncMock(return_value=(pay_response, action_response)),
    )
    pay_mock = mocker.patch(
        "lnbits.core.views.lnurl_api.pay_invoice",
        mocker.AsyncMock(return_value=payment),
    )

    paid = await api_payments_pay_lnurl(
        CreateLnurlPayment(
            res=pay_response, amount=2_000, unit="USD", comment="thanks"
        ),
        wallet_info,
    )
    assert paid.payment_hash == payment.payment_hash
    fetch_mock.assert_awaited_once()
    pay_mock.assert_awaited_once()
    assert pay_mock.await_args is not None
    assert action_response.successAction is not None
    assert pay_mock.await_args.kwargs["extra"] == {
        "stored": True,
        "success_action": action_response.successAction.json(),
        "comment": "thanks",
        "fiat_currency": "USD",
        "fiat_amount": 2.0,
    }

    with pytest.raises(HTTPException, match="Missing LNURL or LnurlPayResponse data."):
        await api_payments_pay_lnurl(CreateLnurlPayment(amount=1), wallet_info)
