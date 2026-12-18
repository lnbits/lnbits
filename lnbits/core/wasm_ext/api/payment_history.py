import hmac
import json
from base64 import b64decode, urlsafe_b64encode

from Cryptodome.Cipher import AES

from lnbits.core.crud.extensions import get_installed_extension, get_user_extension
from lnbits.core.crud.payments import get_wallet_payment_history
from lnbits.core.crud.wallets import get_wallet
from lnbits.core.db import db
from lnbits.core.models.extensions import ExtensionWalletPaymentsGrant
from lnbits.core.models.payments import PaymentHistoryRow
from lnbits.db import Connection
from lnbits.settings import settings

from .models import ListPaymentsRequest, ListPaymentsResponse, WalletPaymentSummary

WALLET_PAYMENTS_READ_PERMISSION = "wallet.payments.read"
_DENIED = "Reading this wallet's payment history is not allowed."


async def list_wallet_payments(
    extension_id: str,
    user_id: str,
    request: ListPaymentsRequest,
    max_response_bytes: int,
) -> ListPaymentsResponse:
    # Check live grants and read the page under the same core DB lock.
    async with db.connect() as conn:
        grant = await _require_grant(extension_id, user_id, request.wallet_id, conn)
        wallet = await get_wallet(request.wallet_id, conn=conn, read_only=True)
        if (
            not wallet
            or wallet.id != request.wallet_id
            or wallet.user != user_id
            or not wallet.can_view_payments
        ):
            raise PermissionError(_DENIED)

        key = _cursor_key(extension_id, user_id, grant.id, request)
        rows = await get_wallet_payment_history(
            wallet,
            limit=request.limit,
            before=_decode_cursor(key, request.cursor) if request.cursor else None,
            from_time=request.from_,
            to_time=request.to,
            direction=request.direction,
            status=request.status,
            tag=request.tag,
            conn=conn,
        )

    page = rows[: request.limit]
    response = ListPaymentsResponse(
        items=[
            WalletPaymentSummary(
                payment_hash=row.payment_hash,
                amount_msat=row.amount,
                fee_msat=abs(row.fee),
                status=row.status,
                timestamp=int(row.time.timestamp()),
                memo=row.memo,
                tag=row.tag,
            )
            for row in page
        ],
        next_cursor=(
            _encode_cursor(key, page[-1]) if len(rows) > request.limit else None
        ),
    )
    if (
        max_response_bytes
        and len(response.model_dump_json().encode()) > max_response_bytes
    ):
        raise ValueError("Payment history exceeds WASM response limit.")
    return response


async def _require_grant(
    extension_id: str, user_id: str, wallet_id: str, conn: Connection
) -> ExtensionWalletPaymentsGrant:
    installed = await get_installed_extension(extension_id, conn)
    if (
        not installed
        or not installed.active
        or settings.lnbits_extensions_deactivate_all
        or not any(
            p.id == WALLET_PAYMENTS_READ_PERMISSION for p in installed.permissions
        )
    ):
        raise PermissionError(_DENIED)
    user_ext = await get_user_extension(user_id, extension_id, conn)
    if not user_ext or not user_ext.active or not user_ext.has_access:
        raise PermissionError(_DENIED)
    grant = ExtensionWalletPaymentsGrant.find(
        user_ext.permissions, WALLET_PAYMENTS_READ_PERMISSION, wallet_id
    )
    if not grant or not grant.enabled:
        raise PermissionError(_DENIED)
    return grant


def _cursor_key(
    extension_id: str, user_id: str, grant_id: str, request: ListPaymentsRequest
) -> bytes:
    if not settings.auth_secret_key:
        raise PermissionError(_DENIED)
    scope = json.dumps(
        [
            "lnbits:wasm:payment-history:v1",
            extension_id,
            user_id,
            grant_id,
            request.model_dump(exclude={"limit", "cursor"}),
        ]
    )
    return hmac.digest(settings.auth_secret_key.encode(), scope.encode(), "sha256")


def _encode_cursor(key: bytes, row: PaymentHistoryRow) -> str:
    # SIV keeps the backend checking ID private and authenticates the position.
    position = json.dumps([row.time.timestamp(), row.checking_id]).encode()
    ciphertext, tag = AES.new(key, AES.MODE_SIV).encrypt_and_digest(position)
    return urlsafe_b64encode(tag + ciphertext).decode()


def _decode_cursor(key: bytes, cursor: str) -> tuple[float, str]:
    try:
        raw = b64decode(cursor, altchars=b"-_", validate=True)
        position = AES.new(key, AES.MODE_SIV).decrypt_and_verify(raw[16:], raw[:16])
        timestamp, checking_id = json.loads(position)
        return timestamp, checking_id
    except ValueError:
        raise ValueError("Invalid payment history cursor.") from None
