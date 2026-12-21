from __future__ import annotations

import time
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from lnurl import LnurlErrorResponse, LnurlPayResponse, LnurlResponseException

from lnbits import bolt11
from lnbits.core.services.lnurl import handle as lnurl_handle
from lnbits.core.services.payments import fee_reserve
from lnbits.settings import settings
from lnbits.utils.crypto import random_secret_and_hash, verify_preimage
from lnbits.utils.exchange_rates import (
    allowed_currencies,
    fiat_amount_as_satoshis,
    get_fiat_rate_and_price_satoshis,
    satoshis_amount_as_fiat,
)

from .lnurl import (
    lnurl_pay_response_int,
    lnurl_pay_response_metadata_json,
    lnurl_pay_response_text,
    normalize_lnurl,
)
from .models import (
    Bolt11Request,
    CurrencyConvertRequest,
    CurrencyConvertResponse,
    CurrencyListResponse,
    CurrencyRateRequest,
    CurrencyRateResponse,
    DecodeInvoiceResponse,
    EmptyRequest,
    FeeReserveRequest,
    FeeReserveResponse,
    FiatToSatsRequest,
    FiatToSatsResponse,
    InvoiceAmountMsatResponse,
    InvoiceExpiryResponse,
    InvoiceMemoResponse,
    InvoicePaymentHashResponse,
    LnurlResolveRequest,
    LnurlResolveResponse,
    RandomSecretAndHashRequest,
    RandomSecretAndHashResponse,
    SatsToFiatRequest,
    SatsToFiatResponse,
    ServerHealthResponse,
    ValidateInvoiceResponse,
    VerifyPreimageRequest,
    VerifyPreimageResponse,
)
from .registry import extension_api_method


class _ExtensionAPIUtilsGroup:
    def __init__(
        self,
        extension_id: str,
        permissions: Iterable[str],
        *,
        authenticated: bool = False,
    ) -> None:
        self.extension_id = extension_id
        self.permissions = set(permissions)
        self.authenticated = authenticated

    def require_permission(self, permission: str | None) -> None:
        if permission and permission not in self.permissions:
            raise PermissionError(
                f"Extension '{self.extension_id}' is missing permission '{permission}'."
            )

    def has_authenticated_context(self) -> bool:
        return self.authenticated


class ExtensionAPIUtils(_ExtensionAPIUtilsGroup):
    def __init__(
        self,
        extension_id: str,
        permissions: Iterable[str],
        *,
        authenticated: bool = False,
    ) -> None:
        super().__init__(extension_id, permissions, authenticated=authenticated)
        self.currencies = ExtensionCurrencyUtils(
            extension_id, self.permissions, authenticated=authenticated
        )
        self.server = ExtensionServerUtils(
            extension_id, self.permissions, authenticated=authenticated
        )
        self.lightning = ExtensionLightningUtils(
            extension_id, self.permissions, authenticated=authenticated
        )
        self.lnurl = ExtensionLnurlUtils(
            extension_id, self.permissions, authenticated=authenticated
        )

    @extension_api_method(
        method_id="utils.fee_reserve",
        namespace="utils",
        name="Calculate fee reserve",
        host_interface="utils",
        host_name="fee_reserve",
        sdk_name="feeReserve",
        description="External payment fee reserve in msat, excluding service fees.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def fee_reserve(self, request: FeeReserveRequest) -> FeeReserveResponse:
        return FeeReserveResponse(fee_reserve_msat=fee_reserve(request.amount_msat))


class ExtensionCurrencyUtils(_ExtensionAPIUtilsGroup):
    @extension_api_method(
        method_id="utils.currencies.list",
        namespace="utils.currencies",
        name="List currencies",
        host_interface="utils-currencies",
        host_name="list_currencies",
        sdk_name="list",
        description="List currencies supported by LNbits exchange-rate conversion.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def list(self, request: EmptyRequest) -> CurrencyListResponse:

        return CurrencyListResponse(currencies=allowed_currencies())

    @extension_api_method(
        method_id="utils.currencies.rate",
        namespace="utils.currencies",
        name="Get currency rate",
        host_interface="utils-currencies",
        host_name="rate",
        sdk_name="rate",
        description="Get sats-per-fiat and BTC price for a currency.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def rate(self, request: CurrencyRateRequest) -> CurrencyRateResponse:

        rate, price = await get_fiat_rate_and_price_satoshis(request.currency)
        return CurrencyRateResponse(rate=rate, price=price)

    @extension_api_method(
        method_id="utils.currencies.convert",
        namespace="utils.currencies",
        name="Convert currency amount",
        host_interface="utils-currencies",
        host_name="convert",
        sdk_name="convert",
        description="Convert between sats, BTC, and supported fiat currencies.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def convert(self, request: CurrencyConvertRequest) -> CurrencyConvertResponse:

        from_currency = request.from_currency
        if from_currency == "sats":
            from_currency = "sat"

        amounts: list[tuple[str, float]] = []
        if from_currency == "sat":
            sats = int(request.amount)
            amounts.append(("BTC", sats / 100_000_000))
            amounts.append(("sats", sats))
            for currency in request.to.split(","):
                currency = currency.strip()
                if currency:
                    amounts.append(
                        (
                            currency.upper(),
                            await satoshis_amount_as_fiat(sats, currency),
                        )
                    )
        else:
            sats = await fiat_amount_as_satoshis(request.amount, from_currency)
            amounts.append((from_currency.upper(), request.amount))
            amounts.append(("sats", sats))
            amounts.append(("BTC", sats / 100_000_000))
        return CurrencyConvertResponse(amounts=amounts)

    @extension_api_method(
        method_id="utils.currencies.fiat_to_sats",
        namespace="utils.currencies",
        name="Convert fiat to sats",
        host_interface="utils-currencies",
        host_name="fiat_to_sats",
        sdk_name="fiatToSats",
        description="Convert a fiat amount to sats.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def fiat_to_sats(self, request: FiatToSatsRequest) -> FiatToSatsResponse:

        return FiatToSatsResponse(
            amount_sat=await fiat_amount_as_satoshis(
                request.amount,
                request.currency,
            )
        )

    @extension_api_method(
        method_id="utils.currencies.sats_to_fiat",
        namespace="utils.currencies",
        name="Convert sats to fiat",
        host_interface="utils-currencies",
        host_name="sats_to_fiat",
        sdk_name="satsToFiat",
        description="Convert a sats amount to fiat.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def sats_to_fiat(self, request: SatsToFiatRequest) -> SatsToFiatResponse:

        return SatsToFiatResponse(
            amount=await satoshis_amount_as_fiat(request.amount, request.currency)
        )


class ExtensionServerUtils(_ExtensionAPIUtilsGroup):
    @extension_api_method(
        method_id="utils.server.health",
        namespace="utils.server",
        name="Server health",
        host_interface="utils-server",
        host_name="health",
        sdk_name="health",
        description="Return basic public LNbits server health data.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def health(self, request: EmptyRequest) -> ServerHealthResponse:

        return ServerHealthResponse(
            server_time=int(time.time()),
            up_time=settings.lnbits_server_up_time,
        )


class ExtensionLnurlUtils(_ExtensionAPIUtilsGroup):
    @extension_api_method(
        method_id="utils.lnurl.resolve",
        namespace="utils.lnurl",
        name="Resolve LNURL-pay",
        host_interface="utils-lnurl",
        host_name="resolve",
        sdk_name="resolve",
        description="Resolve a Lightning Address or LNURL-pay request.",
        required_permission="wallet.pay_invoice",
        require_auth=True,
    )
    async def resolve(self, request: LnurlResolveRequest) -> LnurlResolveResponse:
        normalized_lnurl = normalize_lnurl(request.lnurl)
        response = await lnurl_handle(
            normalized_lnurl,
            user_agent=settings.user_agent,
            timeout=5,
        )
        if isinstance(response, LnurlErrorResponse):
            raise LnurlResponseException(response.reason)
        if not isinstance(response, LnurlPayResponse):
            raise LnurlResponseException(
                "Invalid LNURL response. Expected LnurlPayResponse."
            )

        min_sendable_msat = lnurl_pay_response_int(
            response, "min_sendable", "minSendable"
        )
        max_sendable_msat = lnurl_pay_response_int(
            response, "max_sendable", "maxSendable"
        )
        image = getattr(response, "image", None)
        return LnurlResolveResponse(
            lnurl=normalized_lnurl,
            domain=getattr(response, "domain", None),
            description=lnurl_pay_response_text(response),
            min_sendable_msat=min_sendable_msat,
            max_sendable_msat=max_sendable_msat,
            comment_allowed=lnurl_pay_response_int(
                response, "comment_allowed", "commentAllowed"
            ),
            fixed=bool(
                getattr(
                    response,
                    "fixed",
                    min_sendable_msat == max_sendable_msat,
                )
            ),
            image=str(image) if image is not None else None,
            metadata_json=lnurl_pay_response_metadata_json(response),
        )


class ExtensionLightningUtils(_ExtensionAPIUtilsGroup):
    @extension_api_method(
        method_id="utils.lightning.decode_invoice",
        namespace="utils.lightning",
        name="Decode Lightning invoice",
        host_interface="utils-lightning",
        host_name="decode_invoice",
        sdk_name="decodeInvoice",
        description="Decode a BOLT11 Lightning invoice.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def decode_invoice(self, request: Bolt11Request) -> DecodeInvoiceResponse:
        invoice = _decode_bolt11(request.bolt11)
        return _decoded_invoice_response(invoice)

    @extension_api_method(
        method_id="utils.lightning.validate_invoice",
        namespace="utils.lightning",
        name="Validate Lightning invoice",
        host_interface="utils-lightning",
        host_name="validate_invoice",
        sdk_name="validateInvoice",
        description="Validate whether a string is a BOLT11 Lightning invoice.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def validate_invoice(self, request: Bolt11Request) -> ValidateInvoiceResponse:
        try:
            _decode_bolt11(request.bolt11)
            return ValidateInvoiceResponse(valid=True)
        except Exception as exc:
            return ValidateInvoiceResponse(valid=False, error=str(exc))

    @extension_api_method(
        method_id="utils.lightning.invoice_payment_hash",
        namespace="utils.lightning",
        name="Get Lightning invoice payment hash",
        host_interface="utils-lightning",
        host_name="invoice_payment_hash",
        sdk_name="invoicePaymentHash",
        description="Get the payment hash from a BOLT11 Lightning invoice.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def invoice_payment_hash(
        self, request: Bolt11Request
    ) -> InvoicePaymentHashResponse:
        return InvoicePaymentHashResponse(
            payment_hash=str(_decode_bolt11(request.bolt11).payment_hash)
        )

    @extension_api_method(
        method_id="utils.lightning.invoice_amount_msat",
        namespace="utils.lightning",
        name="Get Lightning invoice amount",
        host_interface="utils-lightning",
        host_name="invoice_amount_msat",
        sdk_name="invoiceAmountMsat",
        description="Get the amount in msat from a BOLT11 Lightning invoice.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def invoice_amount_msat(
        self, request: Bolt11Request
    ) -> InvoiceAmountMsatResponse:
        return InvoiceAmountMsatResponse(
            amount_msat=_invoice_amount_msat(_decode_bolt11(request.bolt11))
        )

    @extension_api_method(
        method_id="utils.lightning.invoice_expiry",
        namespace="utils.lightning",
        name="Get Lightning invoice expiry",
        host_interface="utils-lightning",
        host_name="invoice_expiry",
        sdk_name="invoiceExpiry",
        description="Get the expiry timestamp from a BOLT11 Lightning invoice.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def invoice_expiry(self, request: Bolt11Request) -> InvoiceExpiryResponse:
        return InvoiceExpiryResponse(
            expires_at=_invoice_expires_at(_decode_bolt11(request.bolt11))
        )

    @extension_api_method(
        method_id="utils.lightning.invoice_memo",
        namespace="utils.lightning",
        name="Get Lightning invoice memo",
        host_interface="utils-lightning",
        host_name="invoice_memo",
        sdk_name="invoiceMemo",
        description="Get the memo from a BOLT11 Lightning invoice.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def invoice_memo(self, request: Bolt11Request) -> InvoiceMemoResponse:
        return InvoiceMemoResponse(memo=_invoice_memo(_decode_bolt11(request.bolt11)))

    @extension_api_method(
        method_id="utils.lightning.verify_preimage",
        namespace="utils.lightning",
        name="Verify Lightning preimage",
        host_interface="utils-lightning",
        host_name="verify_preimage",
        sdk_name="verifyPreimage",
        description="Verify that a preimage matches a payment hash.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def verify_preimage(
        self, request: VerifyPreimageRequest
    ) -> VerifyPreimageResponse:

        return VerifyPreimageResponse(
            valid=verify_preimage(request.preimage, request.payment_hash)
        )

    @extension_api_method(
        method_id="utils.lightning.random_secret_and_hash",
        namespace="utils.lightning",
        name="Random Lightning secret and hash",
        host_interface="utils-lightning",
        host_name="random_secret_and_hash",
        sdk_name="randomSecretAndHash",
        description="Create a random secret and matching SHA256 hash.",
        required_permission="utils.basic",
        require_auth=False,
    )
    async def random_secret_and_hash(
        self, request: RandomSecretAndHashRequest
    ) -> RandomSecretAndHashResponse:

        secret, payment_hash = random_secret_and_hash(request.length)
        return RandomSecretAndHashResponse(secret=secret, hash=payment_hash)


def extension_api_utils_method_classes() -> dict[str, type[_ExtensionAPIUtilsGroup]]:
    return {
        "utils": ExtensionAPIUtils,
        "utils.currencies": ExtensionCurrencyUtils,
        "utils.server": ExtensionServerUtils,
        "utils.lnurl": ExtensionLnurlUtils,
        "utils.lightning": ExtensionLightningUtils,
    }


def _decode_bolt11(payment_request: str) -> Any:

    return bolt11.decode(payment_request)


def _decoded_invoice_response(invoice: Any) -> DecodeInvoiceResponse:
    return DecodeInvoiceResponse(
        payment_hash=str(getattr(invoice, "payment_hash", "")) or None,
        amount_msat=_invoice_amount_msat(invoice),
        expiry=_invoice_expiry(invoice),
        expires_at=_invoice_expires_at(invoice),
        memo=_invoice_memo(invoice),
    )


def _invoice_amount_msat(invoice: Any) -> int | None:
    amount_msat = getattr(invoice, "amount_msat", None)
    if amount_msat is None:
        return None
    return int(amount_msat)


def _invoice_expiry(invoice: Any) -> int | None:
    expiry = getattr(invoice, "expiry", None)
    if expiry is None:
        return None
    return int(expiry)


def _invoice_expires_at(invoice: Any) -> int | None:
    expiry_date = getattr(invoice, "expiry_date", None)
    if isinstance(expiry_date, datetime):
        return int(expiry_date.timestamp())

    date = getattr(invoice, "date", None)
    expiry = getattr(invoice, "expiry", None)
    if isinstance(date, datetime) and expiry is not None:
        return int(date.timestamp() + int(expiry))
    if isinstance(date, (int, float)) and expiry is not None:
        return int(date + int(expiry))
    return None


def _invoice_memo(invoice: Any) -> str | None:
    memo = getattr(invoice, "description", None)
    return str(memo) if memo is not None else None
