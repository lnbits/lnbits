import pytest
from bolt11 import decode
from pydantic import ValidationError

from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.models import (
    CreateInvoicePublicRequest,
    CreateInvoiceRequest,
)
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.storage.crud import OWNER_ID_FIELD
from lnbits.helpers import sha256s


@pytest.mark.anyio
@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, 1234),
        ({"expiry": None}, 1234),
        ({"expiry": 60}, 60),
        ({"expiry": 900}, 900),
        ({"expiry": 604800}, 604800),
    ],
)
async def test_wasm_invoice_signed_expiry(
    app, from_wallet, settings, mocker, public, options, expected
):
    mocker.patch.object(settings, "lightning_invoice_expiry", 1234)
    if public:
        mocker.patch(
            "lnbits.core.wasm_ext.api.host.storage_get_public_row",
            return_value={
                "wallet_id": from_wallet.id,
                OWNER_ID_FIELD: sha256s(from_wallet.user),
            },
        )
        grant = {
            "id": "wallet.create_invoice_public",
            "policies": [{"table": "charges", "wallet_field": "wallet_id"}],
        }
        api = ExtensionHostAPI("checkout", [grant], context="public")
        method = "create-invoice-public"
        source = {"source-id": "charge-1"}
    else:
        api = ExtensionHostAPI(
            "checkout", ["wallet.create_invoice"], user_id=from_wallet.user
        )
        method = "create-invoice"
        source = {"wallet-id": from_wallet.id, "tag": "checkout"}

    response = await ExtensionAPIHost(api).invoke(
        method, {**source, "amount": 21, "currency": "sat", "memo": "Test", **options}
    )
    assert decode(response["paymentRequest"]).expiry == expected


@pytest.mark.parametrize("expiry", [-1, 0, 59, 604801, 60.5, 900.0, "900", True])
def test_wasm_invoice_rejects_invalid_expiry(expiry):
    with pytest.raises(ValidationError, match="expiry"):
        CreateInvoiceRequest(
            wallet_id="wallet", amount=21, memo="", tag="checkout", expiry=expiry
        )
    with pytest.raises(ValidationError, match="expiry"):
        CreateInvoicePublicRequest(
            source_id="charge-1", amount=21, currency="sat", expiry=expiry
        )
