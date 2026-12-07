import asyncio
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
)
from lnurl import (
    LnurlAuthResponse,
    LnurlErrorResponse,
    LnurlException,
    LnurlPayResponse,
    LnurlResponseException,
    LnurlWithdrawResponse,
)
from lnurl.models import LnurlResponseModel
from loguru import logger

from lnbits.core.models import Payment
from lnbits.core.models.lnurl import CreateLnurlPayment, LnurlScan
from lnbits.decorators import (
    WalletTypeInfo,
    require_admin_key,
    require_base_invoice_key,
)
from lnbits.helpers import check_callback_url
from lnbits.settings import RedirectPath, settings

from ..services import fetch_lnurl_pay_request, pay_invoice
from ..services.lightning_address import (
    wallet_lightning_address_callback,
    wallet_lightning_address_response,
)
from ..services.lnurl import execute_login as lnurlauth
from ..services.lnurl import handle as lnurl_handle

lnurl_router = APIRouter(tags=["LNURL"])
EXTENSION_LOOKUP_TIMEOUT = 5


@lnurl_router.get(
    "/.well-known/lnurlp/{username}",
    name="lnurl.api_wallet_lightning_address_response",
    openapi_extra={"x-lnbits-local-lnurl": True},
)
async def api_wallet_lightning_address_response(
    username: str, request: Request
) -> LnurlPayResponse | LnurlErrorResponse:
    mode = settings.lnbits_ln_address_mode
    core_response = None
    if mode == "core_first":
        core_response = await wallet_lightning_address_response(username, request)
        if core_response.ok:
            return core_response

    redirect = settings.find_extension_redirect(
        request.url.path, request.get("headers", [])
    )
    if redirect:
        resp = await _check_extension_well_known(
            redirect, request, username, check_base_owner=mode == "extension_first"
        )
        if resp is not None:
            return resp

    if core_response is not None:
        return core_response
    if mode == "extension_only":
        return LnurlErrorResponse(
            reason="Lightning addresses are not supported on this instance."
        )

    return await wallet_lightning_address_response(username, request)


@lnurl_router.get(
    "/api/v1/lnurl/wallet/{username}/cb",
    name="lnurl.api_wallet_lightning_address_callback",
    openapi_extra={"x-lnbits-local-lnurl": True},
)
async def api_wallet_lightning_address_callback(
    username: str, request: Request, amount: int = Query(...)
) -> LnurlErrorResponse | Any:
    return await wallet_lightning_address_callback(username, request, amount)


async def _handle(lnurl: str) -> LnurlResponseModel:
    try:
        if "@" in lnurl:  # lower case lightning addresses
            lnurl = lnurl.lower()
        res = await lnurl_handle(lnurl, user_agent=settings.user_agent, timeout=5)
        if isinstance(res, LnurlErrorResponse):
            raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=res.reason)
    except LnurlException as exc:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail=str(exc)
        ) from exc
    return res


@lnurl_router.get(
    "/api/v1/lnurlscan/{code}",
    dependencies=[Depends(require_base_invoice_key)],
    deprecated=True,
    response_model=LnurlPayResponse
    | LnurlWithdrawResponse
    | LnurlAuthResponse
    | LnurlErrorResponse,
)
async def api_lnurlscan(code: str) -> LnurlResponseModel:
    res = await _handle(code)
    if isinstance(res, LnurlPayResponse | LnurlWithdrawResponse | LnurlAuthResponse):
        check_callback_url(str(res.callback))
    return res


@lnurl_router.post(
    "/api/v1/lnurlscan",
    dependencies=[Depends(require_base_invoice_key)],
    response_model=LnurlPayResponse
    | LnurlWithdrawResponse
    | LnurlAuthResponse
    | LnurlErrorResponse,
)
async def api_lnurlscan_post(scan: LnurlScan) -> LnurlResponseModel:
    return await _handle(scan.lnurl)


@lnurl_router.post("/api/v1/lnurlauth")
async def api_perform_lnurlauth(
    data: LnurlAuthResponse, key_type: WalletTypeInfo = Depends(require_admin_key)
) -> LnurlResponseModel:
    check_callback_url(str(data.callback))
    try:
        res = await lnurlauth(
            res=data,
            seed=key_type.wallet.adminkey,
            user_agent=settings.user_agent,
            timeout=5,
        )
        return res
    except LnurlResponseException as exc:
        logger.warning(exc)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail=str(exc)
        ) from exc


@lnurl_router.post("/api/v1/payments/lnurl")
async def api_payments_pay_lnurl(
    data: CreateLnurlPayment, wallet: WalletTypeInfo = Depends(require_admin_key)
) -> Payment:
    """
    Pay an LNURL payment request.
    Either provice `res` (LnurlPayResponse) or `lnurl` (str) in the `data` object.
    """
    if not data.res and not data.lnurl:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail="Missing LNURL or LnurlPayResponse data.",
        )

    try:
        res, res2 = await fetch_lnurl_pay_request(data=data, wallet=wallet.wallet)
    except LnurlResponseException as exc:
        logger.warning(exc)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail=str(exc)
        ) from exc

    extra: dict[str, Any] = {}
    if res2.disposable is False:
        extra["stored"] = True
    if res2.successAction:
        extra["success_action"] = res2.successAction.json()
    if data.comment:
        extra["comment"] = data.comment
    if data.unit and data.unit != "sat":
        extra["fiat_currency"] = data.unit
        extra["fiat_amount"] = data.amount / 1000

    payment = await pay_invoice(
        wallet_id=wallet.wallet.id,
        payment_request=str(res2.pr),
        description=res.metadata.text,
        extra=extra,
    )

    return payment


async def _check_extension_well_known(
    redirect: RedirectPath, request: Request, username: str, *, check_base_owner: bool
) -> LnurlPayResponse | LnurlErrorResponse | None:
    base, separator, tag = username.partition("+")
    base = base.lower()
    if base in {"", ".", ".."}:
        return LnurlErrorResponse(reason="Invalid Lightning address.")

    try:
        async with (
            asyncio.timeout(EXTENSION_LOOKUP_TIMEOUT),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=request.app),
                base_url=str(request.base_url),
                headers={"accept": "application/json"},
            ) as client,
        ):
            response = await _fetch_extension_address(
                client, redirect, base + separator + tag
            )
            if response is not None or not (separator and check_base_owner):
                return response

            base_response = await _fetch_extension_address(client, redirect, base)
            if isinstance(base_response, LnurlPayResponse):
                return LnurlErrorResponse(
                    reason="This Lightning address does not support this tag."
                )
            return base_response
    except Exception as exc:
        logger.warning(
            f"LNURL lookup in {redirect.ext_id} failed: {type(exc).__name__}"
        )
        return LnurlErrorResponse(
            reason="Could not verify the extension Lightning address."
        )


async def _fetch_extension_address(
    client: httpx.AsyncClient, redirect: RedirectPath, username: str
) -> LnurlPayResponse | LnurlErrorResponse | None:
    """Return None only when the extension reports an unknown address."""
    path = redirect.new_path_from(f"/.well-known/lnurlp/{quote(username, safe='+')}")
    response = await client.get(path)
    if response.status_code == HTTPStatus.NOT_FOUND:
        return None
    response.raise_for_status()
    data = response.json()
    if isinstance(data, dict) and data.get("status") == "ERROR":
        error = LnurlErrorResponse.model_validate(data)
        # Pay Links reports a missing address as an LNURL error with HTTP 200.
        if error.reason == "Lightning address not found.":
            return None
        return error
    return LnurlPayResponse.model_validate(data)
