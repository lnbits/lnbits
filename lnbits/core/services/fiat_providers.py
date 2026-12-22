import asyncio
import hashlib
import hmac
import json
import time
from base64 import b64encode
from contextlib import AsyncExitStack, suppress

import httpx
from loguru import logger

from lnbits.core.crud import get_wallet
from lnbits.core.crud.payments import create_payment, update_payment
from lnbits.core.db import db
from lnbits.core.models import CreatePayment, Payment, PaymentState
from lnbits.core.models.misc import SimpleStatus
from lnbits.core.models.payments import CreateInvoice
from lnbits.core.models.wallets import Wallet, WalletType
from lnbits.db import Connection
from lnbits.fiat import get_fiat_provider
from lnbits.fiat.base import (
    FiatPaymentFailedStatus,
    FiatPaymentPendingStatus,
    FiatPaymentStatus,
    FiatPaymentSuccessStatus,
)
from lnbits.settings import settings
from lnbits.task_manager import task_manager


async def record_cash_payment(
    wallet: Wallet,
    *,
    amount: float,
    unit: str,
    memo: str | None = None,
    internal_memo: str | None = None,
) -> Payment:
    from lnbits.core.services.payments import create_invoice

    if wallet.deleted or wallet.wallet_type != WalletType.FIAT.value or unit == "sat":
        raise ValueError("Cash requires a fiat wallet and currency.")

    data = CreateInvoice(
        amount=amount,
        unit=unit,
        memo=memo,
        internal=True,
        extra={"fiat_method": "cash", "internal_memo": internal_memo},
    )
    async with AsyncExitStack() as transaction:
        conn = await transaction.enter_async_context(db.connect(auto_commit=False))
        payment = await create_invoice(
            wallet_id=wallet.id,
            amount=amount,
            currency=data.unit,
            memo=data.memo or settings.lnbits_site_title,
            internal=data.internal,
            extra=data.extra,
            labels=data.labels,
            conn=conn,
        )
        payment.status = PaymentState.SUCCESS
        await update_payment(
            payment, new_checking_id=f"internal_{payment.checking_id}", conn=conn
        )

        caller = asyncio.current_task()

        async def commit_and_notify() -> None:
            # Leave the stack open for rollback if cancelled before commit starts.
            if caller and caller.cancelling():
                raise asyncio.CancelledError
            await transaction.aclose()
            task_manager.internal_invoice_queue.put_nowait(payment)

        worker = asyncio.create_task(commit_and_notify())
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Resolve the commit even if the caller is cancelled again.
            while not worker.done():
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.shield(worker)
            if not worker.cancelled():
                worker.exception()
            raise
    return payment


async def handle_fiat_payment_confirmation(
    payment: Payment, conn: Connection | None = None
):
    try:
        await _credit_fiat_service_fee_wallet(payment, conn=conn)
    except Exception as e:
        logger.warning(e)

    try:
        await _debit_fiat_service_faucet_wallet(payment, conn=conn)
    except Exception as e:
        logger.warning(e)


async def check_fiat_status(payment: Payment) -> FiatPaymentStatus:
    if not payment.is_internal:
        return FiatPaymentPendingStatus()
    if payment.success:
        return FiatPaymentSuccessStatus()
    if payment.failed:
        return FiatPaymentFailedStatus()

    if not payment.fiat_provider:
        return FiatPaymentPendingStatus()

    checking_id = payment.extra.get("fiat_checking_id")
    if not checking_id:
        return FiatPaymentPendingStatus()

    fiat_provider = await get_fiat_provider(payment.fiat_provider)
    if not fiat_provider:
        return FiatPaymentPendingStatus()
    fiat_status = await fiat_provider.get_invoice_status(checking_id)

    if fiat_status.success:
        payment.status = PaymentState.SUCCESS.value
        await update_payment(payment)
        await handle_fiat_payment_confirmation(payment)
        task_manager.internal_invoice_queue.put_nowait(payment)

    return fiat_status


def check_stripe_signature(
    payload: bytes,
    sig_header: str | None,
    secret: str | None,
    tolerance_seconds=300,
):
    if not sig_header:
        logger.warning("Stripe-Signature header is missing.")
        raise ValueError("Stripe-Signature header is missing.")

    if not secret:
        logger.warning("Stripe webhook signing secret is not set.")
        raise ValueError("Stripe webhook cannot be verified.")

    # Split the Stripe-Signature header
    items = dict(i.split("=") for i in sig_header.split(","))
    timestamp = int(items["t"])
    signature = items["v1"]

    # Check timestamp tolerance
    if abs(time.time() - timestamp) > tolerance_seconds:
        logger.warning("Timestamp outside tolerance.")
        logger.debug(
            f"Current time: {time.time()}, "
            f"Timestamp: {timestamp}, "
            f"Tolerance: {tolerance_seconds} seconds"
        )

        raise ValueError("Timestamp outside tolerance." f"Timestamp: {timestamp}")

    signed_payload = f"{timestamp}.{payload.decode()}"

    # Compute HMAC SHA256 using the webhook secret
    computed_signature = hmac.new(
        key=secret.encode(), msg=signed_payload.encode(), digestmod=hashlib.sha256
    ).hexdigest()

    # Compare signatures using constant time comparison
    if hmac.compare_digest(computed_signature, signature) is not True:
        logger.warning("Stripe signature verification failed.")
        raise ValueError("Stripe signature verification failed.")


async def verify_paypal_webhook(headers, payload: bytes):
    """
    Validate PayPal webhook signatures using the PayPal verify API.
    """
    webhook_id = settings.paypal_webhook_id
    if not webhook_id:
        logger.warning("PayPal webhook ID not set.")
        raise ValueError("PayPal webhook cannot be verified. Missing webhook ID.")

    required_headers = {
        "PAYPAL-TRANSMISSION-ID": headers.get("PAYPAL-TRANSMISSION-ID"),
        "PAYPAL-TRANSMISSION-TIME": headers.get("PAYPAL-TRANSMISSION-TIME"),
        "PAYPAL-TRANSMISSION-SIG": headers.get("PAYPAL-TRANSMISSION-SIG"),
        "PAYPAL-CERT-URL": headers.get("PAYPAL-CERT-URL"),
        "PAYPAL-AUTH-ALGO": headers.get("PAYPAL-AUTH-ALGO"),
    }
    if not all(required_headers.values()):
        logger.warning("Missing PayPal webhook headers.")
        raise ValueError("PayPal webhook cannot be verified. Missing headers.")

    try:
        async with httpx.AsyncClient(base_url=settings.paypal_api_endpoint) as client:
            token_resp = await client.post(
                "/v1/oauth2/token",
                data={"grant_type": "client_credentials"},
                auth=(
                    settings.paypal_client_id or "",
                    settings.paypal_client_secret or "",
                ),
            )
            token_resp.raise_for_status()
            access_token = token_resp.json().get("access_token")
            if not access_token:
                raise ValueError("PayPal token missing in verification flow.")

            verify_resp = await client.post(
                "/v1/notifications/verify-webhook-signature",
                json={
                    "auth_algo": required_headers["PAYPAL-AUTH-ALGO"],
                    "cert_url": required_headers["PAYPAL-CERT-URL"],
                    "transmission_id": required_headers["PAYPAL-TRANSMISSION-ID"],
                    "transmission_sig": required_headers["PAYPAL-TRANSMISSION-SIG"],
                    "transmission_time": required_headers["PAYPAL-TRANSMISSION-TIME"],
                    "webhook_id": webhook_id,
                    "webhook_event": json.loads(payload.decode()),
                },
                headers={"Authorization": f"Bearer {access_token}"},
            )
            verify_resp.raise_for_status()
            verification_status = verify_resp.json().get("verification_status")
            if verification_status != "SUCCESS":
                raise ValueError("PayPal webhook verification failed.")
    except Exception as exc:
        logger.warning(exc)
        raise ValueError("PayPal webhook cannot be verified.") from exc


def check_square_signature(
    payload: bytes,
    sig_header: str | None,
    secret: str | None,
    notification_url: str | None,
):
    if not sig_header:
        logger.warning("Square signature header is missing.")
        raise ValueError("Square signature header is missing.")

    if not secret:
        logger.warning("Square webhook signature key is not set.")
        raise ValueError("Square webhook cannot be verified.")

    if not notification_url:
        logger.warning("Square webhook notification URL is not set.")
        raise ValueError("Square webhook cannot be verified.")

    signed_payload = notification_url.encode() + payload
    computed_signature = b64encode(
        hmac.new(
            key=secret.encode(), msg=signed_payload, digestmod=hashlib.sha256
        ).digest()
    ).decode()

    if hmac.compare_digest(computed_signature, sig_header) is not True:
        logger.warning("Square signature verification failed.")
        raise ValueError("Square signature verification failed.")


def check_revolut_signature(
    payload: bytes,
    sig_header: str | None,
    timestamp_header: str | None,
    secret: str | None,
    tolerance_seconds=300,
):
    if not sig_header:
        logger.warning("Revolut signature header is missing.")
        raise ValueError("Revolut signature header is missing.")

    if not timestamp_header:
        logger.warning("Revolut timestamp header is missing.")
        raise ValueError("Revolut timestamp header is missing.")

    if not secret:
        logger.warning("Revolut webhook signing secret is not set.")
        raise ValueError("Revolut webhook cannot be verified.")

    try:
        timestamp = int(timestamp_header)
    except ValueError as exc:
        logger.warning("Invalid Revolut timestamp.")
        raise ValueError("Invalid Revolut timestamp.") from exc

    timestamp_seconds = timestamp / 1000 if timestamp > 9999999999 else timestamp

    if abs(time.time() - timestamp_seconds) > tolerance_seconds:
        logger.warning("Timestamp outside tolerance.")
        raise ValueError("Timestamp outside tolerance." f"Timestamp: {timestamp}")

    signed_payload = b"v1." + timestamp_header.encode() + b"." + payload
    digest = hmac.new(
        key=secret.encode(), msg=signed_payload, digestmod=hashlib.sha256
    ).hexdigest()
    expected_signature = f"v1={digest}"

    provided_signatures = [sig.strip() for sig in sig_header.split(",") if sig.strip()]
    if not any(
        hmac.compare_digest(expected_signature, provided)
        for provided in provided_signatures
    ):
        logger.warning("Revolut signature verification failed.")
        raise ValueError("Revolut signature verification failed.")


async def test_connection(provider: str) -> SimpleStatus:
    """
    Test the connection to Stripe by checking if the API key is valid.
    This function should be called when setting up or testing the Stripe integration.
    """
    fiat_provider = await get_fiat_provider(provider)
    if not fiat_provider:
        return SimpleStatus(
            success=False,
            message=f"Fiat provider '{provider}' not found.",
        )
    status = await fiat_provider.status()
    if status.error_message:
        return SimpleStatus(
            success=False,
            message=f"Cconnection test failed: {status.error_message}",
        )

    return SimpleStatus(
        success=True,
        message="Connection test successful." f" Balance: {status.balance}.",
    )


async def _credit_fiat_service_fee_wallet(
    payment: Payment, conn: Connection | None = None
):
    fiat_provider_name = payment.fiat_provider
    if not fiat_provider_name:
        return
    if payment.fee == 0:
        return

    limits = settings.get_fiat_provider_limits(fiat_provider_name)
    if not limits:
        return

    if not limits.service_fee_wallet_id:
        return

    memo = (
        f"Service fee for fiat payment of "
        f"{abs(payment.sat)} sats. "
        f"Provider: {fiat_provider_name}. "
        f"Wallet: '{payment.wallet_id}'."
    )
    create_payment_model = CreatePayment(
        wallet_id=limits.service_fee_wallet_id,
        bolt11=payment.bolt11,
        payment_hash=payment.payment_hash,
        amount_msat=abs(payment.fee),
        memo=memo,
    )
    await create_payment(
        checking_id=f"service_fee_{payment.payment_hash}",
        data=create_payment_model,
        status=PaymentState.SUCCESS,
        conn=conn,
    )


async def _debit_fiat_service_faucet_wallet(
    payment: Payment, conn: Connection | None = None
):
    fiat_provider_name = payment.fiat_provider
    if not fiat_provider_name:
        return

    limits = settings.get_fiat_provider_limits(fiat_provider_name)
    if not limits:
        return

    if not limits.service_faucet_wallet_id:
        return

    faucet_wallet = await get_wallet(limits.service_faucet_wallet_id, conn=conn)
    if not faucet_wallet:
        raise ValueError(
            f"Fiat provider '{fiat_provider_name}' faucet wallet not found."
        )

    memo = (
        f"Faucet payment of {abs(payment.sat)} sats. "
        f"Provider: {fiat_provider_name}. "
        f"Wallet: '{payment.wallet_id}'."
    )
    create_payment_model = CreatePayment(
        wallet_id=limits.service_faucet_wallet_id,
        bolt11=payment.bolt11,
        payment_hash=payment.payment_hash,
        amount_msat=-abs(payment.amount),
        memo=memo,
        extra=payment.extra,
    )
    await create_payment(
        checking_id=f"internal_fiat_{fiat_provider_name}_"
        f"faucet_{payment.payment_hash}",
        data=create_payment_model,
        status=PaymentState.SUCCESS,
        conn=conn,
    )
