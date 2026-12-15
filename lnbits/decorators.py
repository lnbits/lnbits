from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Literal

import jwt
from fastapi import Cookie, Depends, Query, Request, Security, WebSocket
from fastapi.exceptions import HTTPException
from fastapi.openapi.models import APIKey, APIKeyIn, SecuritySchemeType
from fastapi.security import APIKeyHeader, APIKeyQuery, HTTPBearer, OAuth2PasswordBearer
from fastapi.security.base import SecurityBase
from loguru import logger
from pydantic.types import UUID4

from lnbits.core.crud import (
    get_account,
    get_account_by_email,
    get_account_by_username,
    get_user_extension,
    get_user_from_account,
    get_wallet,
    get_wallet_for_key,
)
from lnbits.core.crud.users import get_user_access_control_lists
from lnbits.core.crud.wallets import get_base_wallet_for_key
from lnbits.core.db import db
from lnbits.core.models import (
    AccessTokenPayload,
    Account,
    KeyType,
    SimpleStatus,
    User,
    WalletTypeInfo,
)
from lnbits.core.models.users import AccountId, EndpointAccess
from lnbits.core.models.wallets import BaseWallet, BaseWalletTypeInfo
from lnbits.core.services.two_factor import check_two_factor_session
from lnbits.db import Connection, Filter, Filters, TFilterModel
from lnbits.helpers import normalize_path, path_segments, sha256s
from lnbits.settings import AuthMethods, settings
from lnbits.utils.cache import cache

oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="api/v1/auth",
    auto_error=False,
    description="OAuth2 access token for authentication with username and password.",
)
http_bearer = HTTPBearer(
    auto_error=False,
    description="Bearer Token for custom ACL based access control",
)
api_key_header = APIKeyHeader(
    name="X-API-KEY",
    auto_error=False,
    description="Admin or Invoice key for wallet API's",
)
api_key_query = APIKeyQuery(
    name="api-key",
    auto_error=False,
    description="Admin or Invoice key for wallet API's",
)


@dataclass(frozen=True)
class OnchainAuth:
    wallet_id: str


class BaseKeyChecker(SecurityBase):
    def __init__(
        self,
        api_key: str | None = None,
        expected_key_type: KeyType | None = None,
    ):
        self.auto_error: bool = True
        self.expected_key_type = expected_key_type
        self._api_key = api_key
        if api_key:
            openapi_model = APIKey(
                **{"in": APIKeyIn.query},
                type=SecuritySchemeType.apiKey,
                name="X-API-KEY",
                description="Wallet API Key - QUERY",
            )
        else:
            openapi_model = APIKey(
                **{"in": APIKeyIn.header},
                type=SecuritySchemeType.apiKey,
                name="X-API-KEY",
                description="Wallet API Key - HEADER",
            )
        self.model: APIKey = openapi_model  # type: ignore

    def _extract_key_value(self, request):
        key_value = (
            self._api_key
            if self._api_key
            else request.headers.get("X-API-KEY") or request.query_params.get("api-key")
        )

        if not key_value:
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail="No Api Key provided.",
            )

        return key_value

    async def _extract_key_type(self, key_value: str, wallet: BaseWallet) -> KeyType:
        if self.expected_key_type is KeyType.admin and wallet.adminkey != key_value:
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail="Invalid adminkey.",
            )

        key_type = KeyType.admin if wallet.adminkey == key_value else KeyType.invoice
        return key_type


class KeyChecker(BaseKeyChecker):

    def __init__(
        self,
        api_key: str | None = None,
        expected_key_type: KeyType | None = None,
    ):
        super().__init__(api_key, expected_key_type)

    async def __call__(self, request: Request) -> WalletTypeInfo:
        key_value = self._extract_key_value(request)

        async with db.connect() as conn:
            wallet = await get_wallet_for_key(key_value, conn=conn)

            if not wallet:
                raise HTTPException(
                    status_code=HTTPStatus.NOT_FOUND,
                    detail="Wallet not found.",
                )

            request.scope["user_id"] = wallet.user
            await _check_user_access(request, wallet.user, conn=conn)

        key_type = await self._extract_key_type(key_value, wallet)
        return WalletTypeInfo(key_type, wallet)


class LightKeyChecker(BaseKeyChecker):

    def __init__(
        self,
        api_key: str | None = None,
        expected_key_type: KeyType | None = None,
    ):
        super().__init__(api_key, expected_key_type)

    async def __call__(self, request: Request) -> BaseWalletTypeInfo:
        key_value = self._extract_key_value(request)
        cache_key = f"auth:x-api-key:{key_value}"
        cache_time = settings.auth_authentication_cache_minutes * 60

        async with db.connect() as conn:
            if cache_time > 0:
                key_info: BaseWalletTypeInfo | None = cache.get(cache_key)
                if key_info:
                    request.scope["user_id"] = key_info.wallet.user
                    await _check_user_access(request, key_info.wallet.user, conn=conn)
                    await self._extract_key_type(key_value, key_info.wallet)
                    return key_info

            wallet = await get_base_wallet_for_key(key_value, conn=conn)

            if not wallet:
                raise HTTPException(
                    status_code=HTTPStatus.NOT_FOUND,
                    detail="Wallet not found.",
                )
            request.scope["user_id"] = wallet.user
            await _check_user_access(request, wallet.user, conn=conn)

        key_type = await self._extract_key_type(key_value, wallet)
        key_info = BaseWalletTypeInfo(key_type, wallet)

        if cache_time > 0:
            cache.set(cache_key, key_info, expiry=cache_time)
            cache.set(f"auth:wallet:{wallet.id}", wallet, expiry=cache_time)
        return key_info


async def require_admin_key(
    request: Request,
    api_key_header: str = Security(api_key_header),
    api_key_query: str = Security(api_key_query),
) -> WalletTypeInfo:
    check: KeyChecker = KeyChecker(
        api_key=api_key_header or api_key_query,
        expected_key_type=KeyType.admin,
    )
    return await check(request)


async def require_base_admin_key(
    request: Request,
    api_key_header: str = Security(api_key_header),
    api_key_query: str = Security(api_key_query),
) -> BaseWalletTypeInfo:
    check: LightKeyChecker = LightKeyChecker(
        api_key=api_key_header or api_key_query,
        expected_key_type=KeyType.admin,
    )
    return await check(request)


async def require_invoice_key(
    request: Request,
    api_key_header: str = Security(api_key_header),
    api_key_query: str = Security(api_key_query),
) -> WalletTypeInfo:
    check: KeyChecker = KeyChecker(
        api_key=api_key_header or api_key_query,
        expected_key_type=KeyType.invoice,
    )
    return await check(request)


async def check_websocket_wallet_access(websocket: WebSocket, wallet_id: str) -> None:
    # Apply the same GET access rules as the wallet and payment read APIs.
    request = Request({**websocket.scope, "type": "http", "method": "GET"})
    key = websocket.headers.get("x-api-key")
    if key:
        wallet = (
            await KeyChecker(api_key=key, expected_key_type=KeyType.invoice)(request)
        ).wallet
    else:
        scheme, _, token = websocket.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            origin_scheme = "https" if websocket.url.scheme == "wss" else "http"
            origin = f"{origin_scheme}://{websocket.url.netloc}"
            if websocket.headers.get("origin") != origin:
                raise HTTPException(403, "Same-origin session required.")
            token = websocket.cookies.get("cookie_access_token", "")
        account = await check_account_exists(request, token)
        acl = await optional_acl_token_payload(token)
        if acl and acl.api_token_id:
            await _check_account_api_access(
                account.id, acl.api_token_id, "/api/v1/payments", "GET"
            )
        owned_wallet = await get_wallet(wallet_id)
        if not owned_wallet or owned_wallet.user != account.id:
            raise HTTPException(403, "Wallet access denied.")
        wallet = owned_wallet
    if wallet.id != wallet_id or not wallet.can_view_payments:
        raise HTTPException(403, "Wallet access denied.")


async def require_base_invoice_key(
    request: Request,
    api_key_header: str = Security(api_key_header),
    api_key_query: str = Security(api_key_query),
) -> BaseWalletTypeInfo:
    check: LightKeyChecker = LightKeyChecker(
        api_key=api_key_header or api_key_query,
        expected_key_type=KeyType.invoice,
    )
    return await check(request)


async def require_onchain_read(
    info: WalletTypeInfo = Depends(require_invoice_key),
) -> OnchainAuth:
    if not info.wallet.is_onchain_wallet:
        raise HTTPException(403, "An onchain wallet key is required")
    return OnchainAuth(wallet_id=info.wallet.id)


async def require_onchain_admin(
    info: WalletTypeInfo = Depends(require_admin_key),
) -> OnchainAuth:
    if not info.wallet.is_onchain_wallet:
        raise HTTPException(403, "An onchain wallet key is required")
    return OnchainAuth(wallet_id=info.wallet.id)


async def check_access_token(
    header_access_token: Annotated[str | None, Depends(oauth2_scheme)],
    cookie_access_token: Annotated[str | None, Cookie()] = None,
    bearer_access_token: Annotated[str | None, Depends(http_bearer)] = None,
) -> str | None:
    return header_access_token or cookie_access_token or bearer_access_token


async def check_account_id_exists(
    r: Request,
    access_token: Annotated[str | None, Depends(check_access_token)],
    usr: UUID4 | None = None,
) -> AccountId:
    cache_key: str | None = None
    if access_token:
        cache_key = f"auth:access_token:{sha256s(access_token)}"
    # User-ID authentication must see newly configured passwords on every request.

    async with db.connect() as conn:
        if cache_key and settings.auth_authentication_cache_minutes > 0:
            account_id = cache.get(cache_key)
            if account_id:
                payload = _decode_access_token(access_token) if access_token else None
                if payload and payload.api_token_id:
                    await _check_account_api_access(
                        account_id.id,
                        payload.api_token_id,
                        r["path"],
                        r["method"],
                        conn=conn,
                    )
                await check_two_factor_session(
                    account_id.id, payload, r["path"], r["method"], conn
                )
                r.scope["user_id"] = account_id.id
                await _check_user_access(r, account_id.id, conn=conn)
                return account_id

        account = await _check_account_exists(r, access_token, usr, conn=conn)
        account_id = AccountId(id=account.id)

        if cache_key and settings.auth_authentication_cache_minutes > 0:
            cache.set(
                cache_key,
                account_id,
                expiry=settings.auth_authentication_cache_minutes * 60,
            )

    return account_id


def check_passwordless_account(account: Account) -> None:
    if account.has_password:
        raise HTTPException(
            HTTPStatus.FORBIDDEN, "This account requires password login."
        )


async def check_account_exists(
    r: Request,
    access_token: Annotated[str | None, Depends(check_access_token)],
    usr: UUID4 | None = None,
) -> Account:
    return await _check_account_exists(r, access_token, usr)


async def _check_account_exists(
    r: Request,
    access_token: Annotated[str | None, Depends(check_access_token)],
    usr: UUID4 | None = None,
    conn: Connection | None = None,
) -> Account:
    """
    Check that the account exists based on access token or user id.
    More performant version of `check_user_exists`.
    Unlike `check_user_exists`, this function:
      - does not fetch the user wallets
      - caches the account info based on settings cache time
    """
    async with db.reuse_conn(conn) if conn else db.connect() as new_conn:
        if access_token:
            account = await _get_account_from_token(
                access_token, r["path"], r["method"], conn=new_conn
            )
        elif usr and settings.is_auth_method_allowed(AuthMethods.user_id_only):
            account = await get_account(usr.hex, conn=new_conn)
            if account and account.is_admin:
                raise HTTPException(
                    HTTPStatus.FORBIDDEN, "User id only access for admins is forbidden."
                )
            if account:
                check_passwordless_account(account)
        else:
            raise HTTPException(
                HTTPStatus.UNAUTHORIZED, "Missing user ID or access token."
            )

        if not account:
            raise HTTPException(HTTPStatus.UNAUTHORIZED, "User not found.")

        if not access_token:
            await check_two_factor_session(
                account.id, None, r["path"], r["method"], new_conn
            )

        r.scope["user_id"] = account.id
        await _check_user_access(r, account.id, conn=new_conn)
        # Wallet keys also set user_id. Only account authentication grants UI settings.
        r.state.ui_role = (
            "admin" if account.is_admin and account.has_password else "user"
        )

    return account


async def check_user_exists(
    r: Request,
    access_token: Annotated[str | None, Depends(check_access_token)],
    usr: UUID4 | None = None,
) -> User:
    async with db.connect() as conn:
        account = await _check_account_exists(r, access_token, usr, conn=conn)
        user = await get_user_from_account(account, conn=conn)
    if not user:
        raise HTTPException(HTTPStatus.UNAUTHORIZED, "User not found.")

    return user


async def optional_user_id(
    r: Request,
    access_token: Annotated[str | None, Depends(check_access_token)],
    usr: UUID4 | None = None,
) -> str | None:
    if access_token:
        account = await _get_account_from_token(access_token, r["path"], r["method"])
        return account.id if account else None
    if usr and settings.is_auth_method_allowed(AuthMethods.user_id_only):
        account = await _check_account_exists(r, None, usr)
        return account.id

    return None


async def access_token_payload(
    access_token: Annotated[str | None, Depends(check_access_token)],
) -> AccessTokenPayload:
    if not access_token:
        raise HTTPException(HTTPStatus.UNAUTHORIZED, "Missing access token.")

    payload: dict = jwt.decode(access_token, settings.auth_secret_key, ["HS256"])
    return AccessTokenPayload(**payload)


async def optional_acl_token_payload(
    access_token: Annotated[str | None, Depends(check_access_token)],
) -> AccessTokenPayload | None:
    if not access_token:
        return None
    payload = _decode_access_token(access_token)
    return payload if payload.api_token_id else None


async def check_api_write_access(
    request: Request,
    account_id: Annotated[AccountId, Depends(check_account_id_exists)],
    acl_token: Annotated[
        AccessTokenPayload | None, Depends(optional_acl_token_payload)
    ],
) -> bool:
    """Check current endpoint write access, including unrestricted authentication."""
    if not acl_token or not acl_token.api_token_id:
        return True
    endpoint = await _check_account_api_access(
        account_id.id,
        acl_token.api_token_id,
        request["path"],
        request["method"],
    )
    return endpoint.write


async def check_admin(
    account: Annotated[Account, Depends(check_account_exists)],
) -> Account:
    if (
        account.id != settings.super_user
        and account.id not in settings.lnbits_admin_users
    ):
        raise HTTPException(
            HTTPStatus.FORBIDDEN, "User not authorized. No admin privileges."
        )
    if not account.has_password:
        raise HTTPException(
            HTTPStatus.FORBIDDEN, "Admin users must have credentials configured."
        )

    return account


async def check_super_user(
    account: Annotated[Account, Depends(check_admin)],
) -> Account:
    if account.id != settings.super_user:
        raise HTTPException(
            HTTPStatus.FORBIDDEN, "User not authorized. No super user privileges."
        )
    if not account.has_password:
        raise HTTPException(
            HTTPStatus.FORBIDDEN, "Super user must have credentials configured."
        )
    return account


def parse_filters(model: type[TFilterModel]):
    """
    Parses the query params as filters.
    :param model: model used for validation of filter values
    """

    def dependency(
        request: Request,
        limit: int | None = Query(None, ge=0),
        offset: int | None = Query(None, ge=0),
        sortby: str | None = None,
        direction: Literal["asc", "desc"] | None = None,
        search: str | None = Query(None, description="Text based search"),
    ):
        params = request.query_params
        filters = []
        for i, key in enumerate(params.keys()):
            try:
                filters.append(Filter.parse_query(key, params.getlist(key), model, i))
            except ValueError:
                continue

        return Filters(
            filters=filters,
            limit=limit,
            offset=offset,
            sortby=sortby,
            direction=direction,
            search=search,
            model=model,
        )

    return dependency


async def check_user_extension_access(
    user_id: str, ext_id: str, conn: Connection | None = None
) -> SimpleStatus:
    """
    Check if the user has access to a particular extension.
    Raises HTTP Forbidden if the user is not allowed.
    """
    restricted = settings.is_admin_extension(ext_id) and not settings.is_admin_user(
        user_id
    )
    installed = settings.is_installed_extension_id(ext_id)
    if restricted or installed:
        assignment = await get_user_extension(user_id, ext_id, conn=conn)
        if restricted and not (assignment and assignment.admin_access_granted):
            return SimpleStatus(
                success=False, message=f"User not authorized for extension '{ext_id}'."
            )
        if not assignment or not assignment.active:
            return SimpleStatus(
                success=False, message=f"Extension '{ext_id}' not enabled."
            )
    return SimpleStatus(success=True, message="OK")


async def _check_user_access(r: Request, user_id: str, conn: Connection | None = None):
    if not settings.is_user_allowed(user_id):
        raise HTTPException(HTTPStatus.FORBIDDEN, "User not allowed.")
    await _check_user_extension_access(user_id, r["path"], conn=conn)


async def _check_user_extension_access(
    user_id: str, path: str, conn: Connection | None = None
):
    ext_id = _extension_id_from_request_path(path)
    status = await check_user_extension_access(user_id, ext_id, conn=conn)
    if not status.success:
        raise HTTPException(
            HTTPStatus.FORBIDDEN,
            status.message,
        )


def _extension_id_from_request_path(path: str) -> str:
    segments = path_segments(path)
    if len(segments) >= 2 and segments[0] == "ext":
        return segments[1]
    if len(segments) >= 4 and segments[:3] == ["api", "v1", "ext"]:
        return segments[3]
    return segments[0]


async def _get_account_from_token(
    access_token: str, path: str, method: str, conn: Connection | None = None
) -> Account | None:
    payload = _decode_access_token(access_token)
    return await _get_account_from_jwt_payload(payload, path, method, conn=conn)


def _decode_access_token(access_token: str) -> AccessTokenPayload:
    try:
        payload: dict = jwt.decode(access_token, settings.auth_secret_key, ["HS256"])
        return AccessTokenPayload(**payload)

    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            HTTPStatus.UNAUTHORIZED, "Session expired.", {"token-expired": "true"}
        ) from exc
    except jwt.PyJWTError as exc:
        logger.debug(exc)
        raise HTTPException(HTTPStatus.UNAUTHORIZED, "Invalid access token.") from exc


async def _get_account_from_jwt_payload(
    payload: AccessTokenPayload, path: str, method: str, conn: Connection | None = None
) -> Account | None:
    account = None
    if payload.usr:
        account = await get_account(payload.usr, conn=conn)
    elif payload.sub:
        account = await get_account_by_username(payload.sub, conn=conn)
    elif payload.email:
        account = await get_account_by_email(payload.email, conn=conn)

    if not account:
        return None

    if payload.api_token_id:
        await _check_account_api_access(
            account.id, payload.api_token_id, path, method, conn=conn
        )

    await check_two_factor_session(account.id, payload, path, method, conn)

    return account


async def _check_account_api_access(
    user_id: str, token_id: str, path: str, method: str, conn: Connection | None = None
) -> EndpointAccess:
    segments = path.split("/")
    if len(segments) < 3:
        raise HTTPException(HTTPStatus.FORBIDDEN, "Not an API endpoint.")

    acls = await get_user_access_control_lists(user_id, conn=conn)
    acl = acls.get_acl_by_token_id(token_id)
    if not acl:
        raise HTTPException(HTTPStatus.FORBIDDEN, "Invalid token id.")

    path = "/" + "/".join(path_segments(path)[:3])
    endpoint = acl.get_endpoint(path)
    if not endpoint:
        raise HTTPException(HTTPStatus.FORBIDDEN, "Path not allowed.")
    if not endpoint.supports_method(method):
        raise HTTPException(HTTPStatus.FORBIDDEN, "Method not allowed.")
    return endpoint


def url_for_interceptor(original_method):
    def normalize_url(self, *args, **kwargs):
        url = original_method(self, *args, **kwargs)
        return url.replace(path=normalize_path(url.path))

    return normalize_url


# Upgraded extensions modify the path.
# This interceptor ensures that the path is normalized.
Request.url_for = url_for_interceptor(Request.url_for)  # type: ignore[method-assign]


async def check_admin_ui() -> None:
    if not settings.lnbits_admin_ui:
        raise HTTPException(
            status_code=HTTPStatus.SERVICE_UNAVAILABLE, detail="Admin UI is disabled."
        )


async def check_first_install():
    if not settings.first_install:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail="Super user account has already been configured.",
        )


def check_blockexplorer_public() -> None:
    if (
        not settings.lnbits_blockexplorer_enabled
        or not settings.lnbits_blockexplorer_public_api
    ):
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail="Public block explorer is disabled.",
        )


async def check_blockexplorer_access(
    r: Request,
    access_token: Annotated[str | None, Depends(check_access_token)],
    usr: UUID4 | None = None,
) -> User:
    if not settings.lnbits_blockexplorer_enabled:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail="Block explorer is disabled.",
        )

    return await check_user_exists(r, access_token, usr)
