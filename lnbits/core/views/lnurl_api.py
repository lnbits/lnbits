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
from pydantic import ValidationError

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
    LIGHTNING_ADDRESS_REGEX,
    wallet_lightning_address_callback,
    wallet_lightning_address_response,
)
from ..services.lnurl import execute_login as lnurlauth
from ..services.lnurl import handle as lnurl_handle
from ..services.lnurl import local_lnurl_route

lnurl_router = APIRouter(tags=["LNURL"])


@lnurl_router.get(
    "/.well-known/lnurlp/{username}",
    name="lnurl.api_wallet_lightning_address_response",
    openapi_extra={"x-lnbits-local-lnurl": True},
)
async def api_wallet_lightning_address_response(
    username: str, request: Request
) -> LnurlPayResponse | LnurlErrorResponse:
    username = username.lower()
    mode = settings.lnbits_ln_address_mode
    core_response = None
    if mode == "core_first":
        core_response = await wallet_lightning_address_response(username, request)
        if core_response.ok:
            return core_response

    path = f"/.well-known/lnurlp/{quote(username, safe='+')}"
    redirect = settings.find_extension_redirect(path, request.get("headers", []))
    if redirect:
        if settings.address_handler_reserved(redirect.ext_id):
            return LnurlErrorResponse(reason="Lightning address handler unavailable.")
        resp = await _check_extension_well_known(redirect, path, username, request)
        if resp is not None and (resp.ok or redirect.wasm):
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
    redirect: RedirectPath, path: str, username: str, request: Request
) -> LnurlPayResponse | LnurlErrorResponse | None:
    failure = LnurlErrorResponse(reason="Lightning address lookup failed.")
    if request.client is None:
        return failure
    try:
        target: str | httpx.URL = redirect.new_path_from(path)
        if redirect.wasm:
            parts = username.split("+")
            if (
                len(parts) > 2
                or username in {".", ".."}
                or not all(LIGHTNING_ADDRESS_REGEX.fullmatch(p) for p in parts)
            ):
                return failure
            target = httpx.URL(str(request.base_url)).join(target)
            route = local_lnurl_route(target, request.app)
            if (
                not route
                or route.path
                != f"/api/v1/ext/{redirect.ext_id}{redirect.redirect_to_path}"
            ):
                return failure
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=request.app, client=request.client),
            base_url=str(request.base_url),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            # ASGITransport does not enforce HTTPX's network timeouts.
            async with asyncio.timeout(5 if redirect.wasm else None):
                response = await client.get(
                    target, headers={"accept": "application/json"}
                )

        response.raise_for_status()
        if redirect.wasm:
            return _wasm_address_response(response, redirect.ext_id, request)
        response_data = response.json()
        try:
            return LnurlPayResponse.model_validate(response_data)
        except ValidationError:
            return LnurlErrorResponse.model_validate(response_data)
    except Exception:
        logger.warning(f"Failed to resolve Lightning address via '{redirect.ext_id}'.")
        return failure if redirect.wasm else None


def _wasm_address_response(
    response: httpx.Response, ext_id: str, request: Request
) -> LnurlPayResponse | None:
    """Only an explicit miss may change the recipient to a core wallet."""
    data = response.json()
    if response.status_code != HTTPStatus.OK or not isinstance(data, dict):
        raise ValueError("Invalid Lightning address response.")
    if (
        data.keys() == {"status", "code", "reason"}
        and data["status"] == "ERROR"
        and data["code"] == "ADDRESS_NOT_FOUND"
        and isinstance(data["reason"], str)
        and data["reason"].strip()
    ):
        return None
    if data.get("tag") != "payRequest" or data.get("status", "OK") != "OK":
        raise ValueError("Expected an LNURL pay request.")
    pay = LnurlPayResponse.model_validate(data)
    callback = local_lnurl_route(httpx.URL(str(pay.callback)), request.app)
    if not callback or not callback.path.startswith(f"/api/v1/ext/{ext_id}/"):
        raise ValueError("Invalid Lightning address callback.")
    return pay
