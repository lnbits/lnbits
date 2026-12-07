from http import HTTPStatus
from typing import Literal
from uuid import uuid4

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Query,
    WebSocket,
)

from lnbits.core.crud.wallets import (
    WalletAlreadyConfiguredError,
    clear_onchain_wallet_data,
    clear_wallet_cache,
    create_wallet,
    get_onchain_wallet,
    get_wallets_paginated,
    update_onchain_wallet_config,
)
from lnbits.core.models import CreateWallet, KeyType, Wallet, WalletTypeInfo
from lnbits.core.models.lnurl import StoredPayLink, StoredPayLinks
from lnbits.core.models.misc import SimpleStatus
from lnbits.core.models.users import Account, AccountId
from lnbits.core.models.wallets import (
    CreateOnchainWallet,
    OnchainConfig,
    OnchainWallet,
    OnchainWalletConfigResponse,
    WalletsFilters,
    WalletSharePermission,
    WalletType,
)
from lnbits.core.services.blockexplorer import (
    ExplorerNotAllowedError,
    explorer_url,
    local_explorer_network,
    provider_name,
    validate_mempool_endpoint,
)
from lnbits.core.services.lightning_address import set_wallet_lightning_address
from lnbits.core.services.onchain import request_scan
from lnbits.core.services.wallets import (
    create_lightning_shared_wallet,
    delete_wallet_share,
    get_wallet_addresses,
    init_onchain_wallet,
    invite_to_wallet,
    reject_wallet_invitation,
    update_wallet_share_permissions,
)
from lnbits.core.services.websockets import wallet_websocket_manager
from lnbits.db import Filters, Page
from lnbits.decorators import (
    OnchainAuth,
    check_account_exists,
    check_account_id_exists,
    check_api_write_access,
    check_websocket_wallet_access,
    parse_filters,
    require_admin_key,
    require_invoice_key,
    require_onchain_admin,
    require_onchain_read,
)
from lnbits.helpers import generate_filter_params_openapi
from lnbits.settings import settings

from ..crud import (
    delete_wallet,
    get_wallet,
    update_wallet,
)

wallet_router = APIRouter(prefix="/api/v1/wallet", tags=["Wallet"])


@wallet_router.websocket("/ws/{wallet_id}")
async def wallet_websocket(websocket: WebSocket, wallet_id: str) -> None:
    async def check_access() -> None:
        await check_websocket_wallet_access(websocket, wallet_id)

    try:
        await check_access()
    except HTTPException:
        await websocket.close(code=1008)
        return
    conn = await wallet_websocket_manager.connect(wallet_id, websocket, check_access)
    await wallet_websocket_manager.listen(conn)


@wallet_router.get("")
async def api_wallet(key_info: WalletTypeInfo = Depends(require_invoice_key)):
    res = {
        "name": key_info.wallet.name,
        "balance": key_info.wallet.balance_msat,
    }
    if key_info.key_type == KeyType.admin:
        res["id"] = key_info.wallet.id
    return res


@wallet_router.get(
    "/paginated",
    name="Wallet List",
    summary="get paginated list of user wallets",
    response_description="list of user wallets",
    response_model=Page[Wallet],
    openapi_extra=generate_filter_params_openapi(WalletsFilters),
)
async def api_wallets_paginated(
    account_id: AccountId = Depends(check_account_id_exists),
    filters: Filters = Depends(parse_filters(WalletsFilters)),
    can_write: bool = Depends(check_api_write_access),
):
    page = await get_wallets_paginated(
        user_id=account_id.id,
        filters=filters,
    )

    page.data = [wallet.copy_with_keys(keep=can_write) for wallet in page.data]
    return page


@wallet_router.put("/share/invite")
async def api_invite_wallet_share(
    data: WalletSharePermission, key_info: WalletTypeInfo = Depends(require_admin_key)
) -> WalletSharePermission:
    return await invite_to_wallet(key_info.wallet, data)


@wallet_router.delete("/share/invite/{share_request_id}")
async def api_reject_wallet_invitation(
    share_request_id: str, invited_user: Account = Depends(check_account_exists)
) -> SimpleStatus:
    await reject_wallet_invitation(invited_user.id, share_request_id)
    return SimpleStatus(success=True, message="Invitation rejected.")


@wallet_router.put("/share")
async def api_accept_wallet_share_request(
    data: WalletSharePermission, key_info: WalletTypeInfo = Depends(require_admin_key)
) -> WalletSharePermission:
    return await update_wallet_share_permissions(key_info.wallet, data)


@wallet_router.delete("/share/{share_request_id}")
async def api_delete_wallet_share_permissions(
    share_request_id: str, key_info: WalletTypeInfo = Depends(require_admin_key)
) -> SimpleStatus:
    return await delete_wallet_share(key_info.wallet, share_request_id)


@wallet_router.put("/{new_name}")
async def api_update_wallet_name(
    new_name: str, key_info: WalletTypeInfo = Depends(require_admin_key)
):
    wallet = await get_wallet(key_info.wallet.id)
    if not wallet:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Wallet not found")
    wallet.name = new_name

    await update_wallet(wallet)
    return {
        "id": wallet.id,
        "name": wallet.name,
        "balance": wallet.balance_msat,
    }


@wallet_router.put("/reset/{wallet_id}")
async def api_reset_wallet_keys(
    wallet_id: str,
    account_id: AccountId = Depends(check_account_id_exists),
) -> Wallet:
    wallet = await get_wallet(wallet_id)
    if not wallet or wallet.user != account_id.id:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Wallet not found")

    clear_wallet_cache(wallet)

    wallet.adminkey = uuid4().hex
    wallet.inkey = uuid4().hex
    await update_wallet(wallet)
    return wallet


@wallet_router.put("/stored_paylinks/{wallet_id}")
async def api_put_stored_paylinks(
    wallet_id: str,
    data: StoredPayLinks,
    key_info: WalletTypeInfo = Depends(require_admin_key),
) -> list[StoredPayLink]:
    if key_info.wallet.id != wallet_id:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail="You cannot modify this wallet"
        )
    key_info.wallet.stored_paylinks.links = data.links
    wallet = await update_wallet(key_info.wallet)
    return wallet.stored_paylinks.links


@wallet_router.patch("", response_model_exclude={"user"})
async def api_update_wallet(
    name: str | None = Body(None),
    icon: str | None = Body(None),
    color: str | None = Body(None),
    currency: str | None = Body(None),
    pinned: bool | None = Body(None),
    lightning_address: str | None = Body(None),
    key_info: WalletTypeInfo = Depends(require_admin_key),
) -> Wallet:
    wallet = await get_wallet(key_info.wallet.id)
    if not wallet:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Wallet not found")
    wallet.name = name or wallet.name
    wallet.extra.icon = icon or wallet.extra.icon
    wallet.extra.color = color or wallet.extra.color
    wallet.extra.pinned = pinned if pinned is not None else wallet.extra.pinned
    wallet.currency = currency if currency is not None else wallet.currency

    if lightning_address and wallet.is_onchain_wallet:
        raise HTTPException(400, "Onchain wallets use Bitcoin receive addresses")
    if lightning_address and lightning_address != wallet.lightning_address:
        if not settings.lnbits_allow_custom_wallet_lightning_addresses:
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail="Users cannot specify Lightning Addresses.",
            )
        # too much logic here
        wallet = await set_wallet_lightning_address(
            wallet=wallet,
            local_part=lightning_address,
            charge=True,
        )
        return wallet

    await update_wallet(wallet)
    return wallet


@wallet_router.delete("/{wallet_id}")
async def api_delete_wallet(
    wallet_id: str, account_id: AccountId = Depends(check_account_id_exists)
) -> None:
    wallet = await get_wallet(wallet_id)
    if not wallet or wallet.user != account_id.id:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Wallet not found")

    await delete_wallet(
        user_id=wallet.user,
        wallet_id=wallet.id,
    )


@wallet_router.post("")
async def api_create_wallet(
    data: CreateWallet, account_id: AccountId = Depends(check_account_id_exists)
) -> Wallet:

    if data.wallet_type not in list(WalletType):
        raise HTTPException(
            HTTPStatus.BAD_REQUEST,
            f"Wallet type {data.wallet_type} does not exist.",
        )

    if data.wallet_type == WalletType.LIGHTNING_SHARED:
        if not data.shared_wallet_id:
            raise HTTPException(
                HTTPStatus.BAD_REQUEST,
                "Shared wallet ID is required for shared wallets.",
            )
        return await create_lightning_shared_wallet(
            user_id=account_id.id,
            source_wallet_id=data.shared_wallet_id,
        )

    if data.wallet_type == WalletType.FIAT and not settings.can_create_fiat_wallet(
        account_id.id
    ):
        raise HTTPException(
            HTTPStatus.FORBIDDEN, "Fiat wallets are not enabled for this user."
        )

    return await create_wallet(
        user_id=account_id.id,
        wallet_name=data.name,
        wallet_type=data.wallet_type,
        currency=data.currency,
        onchain_network=data.onchain_network,
    )


@wallet_router.get("/onchain", response_model_exclude={"adminkey", "inkey", "user"})
async def api_wallets_retrieve(
    network: Literal["Mainnet", "Testnet", "Testnet4"] | None = Query(None),
    auth: OnchainAuth = Depends(require_onchain_read),
) -> OnchainWallet | None:
    wallet = await get_onchain_wallet(auth.wallet_id)
    if not wallet or not wallet.onchain_wallet_kind:
        return None
    if network and wallet.onchain_network != network:
        return None
    return wallet


@wallet_router.post("/onchain", response_model_exclude={"adminkey", "inkey", "user"})
async def api_wallet_create_or_update(
    data: CreateOnchainWallet,
    auth: OnchainAuth = Depends(require_onchain_admin),
) -> OnchainWallet:
    wallet = await get_onchain_wallet(auth.wallet_id)
    if not wallet:
        raise HTTPException(HTTPStatus.NOT_FOUND, "Wallet does not exist.")
    if (wallet.onchain_network or "Mainnet") != data.network:
        raise HTTPException(400, "Bitcoin network does not match this LNbits wallet")
    try:
        wallet = await init_onchain_wallet(data, wallet)
    except WalletAlreadyConfiguredError as exc:
        raise HTTPException(HTTPStatus.CONFLICT, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail=str(exc)
        ) from exc
    if not wallet or not wallet.onchain_wallet_kind:
        raise HTTPException(HTTPStatus.NOT_FOUND, "Wallet does not exist.")
    await get_wallet_addresses(wallet)
    request_scan(auth.wallet_id)
    return wallet


@wallet_router.delete("/onchain/{wallet_id}")
async def api_wallet_delete(
    wallet_id: str,
    auth: OnchainAuth = Depends(require_onchain_admin),
):
    if wallet_id != auth.wallet_id:
        raise HTTPException(HTTPStatus.NOT_FOUND, "Wallet does not exist.")
    wallet = await get_onchain_wallet(wallet_id)
    if not wallet or not wallet.onchain_wallet_kind:
        raise HTTPException(HTTPStatus.NOT_FOUND, "Wallet does not exist.")
    if wallet.onchain_wallet_kind == "hot":
        raise HTTPException(
            HTTPStatus.CONFLICT,
            "Hot wallets cannot be deleted while they hold signing keys."
            " Keep the wallet for recovery and transaction history.",
        )
    try:
        await clear_onchain_wallet_data(wallet_id)
    except ValueError as exc:
        raise HTTPException(HTTPStatus.CONFLICT, str(exc)) from exc
    return "", HTTPStatus.NO_CONTENT


@wallet_router.put("/onchain/config")
async def api_update_config(
    data: OnchainConfig,
    network: Literal["Mainnet", "Testnet", "Testnet4"] = Query(...),
    auth: OnchainAuth = Depends(require_onchain_admin),
) -> OnchainWalletConfigResponse:
    if data.explorer_provider == "lnbits" and local_explorer_network() != network:
        raise HTTPException(
            400, "LNbits block explorer is unavailable for this network"
        )
    wallet = await get_onchain_wallet(auth.wallet_id)
    if not wallet:
        raise HTTPException(HTTPStatus.NOT_FOUND, "Wallet does not exist.")
    if wallet.onchain_wallet_kind and wallet.onchain_network != network:
        raise HTTPException(
            HTTPStatus.CONFLICT,
            "Create another LNbits wallet to use a different Bitcoin network",
        )
    if provider_name(data, network) == "mempool":
        try:
            validate_mempool_endpoint(data.mempool_endpoint)
        except ExplorerNotAllowedError as exc:
            raise HTTPException(HTTPStatus.BAD_REQUEST, str(exc)) from exc
    await update_onchain_wallet_config(data, wallet_id=auth.wallet_id, network=network)
    request_scan(auth.wallet_id)
    response_data = data.model_dump()
    response_data["explorer_provider"] = provider_name(data, network)
    response_data["network"] = network
    return OnchainWalletConfigResponse(
        **response_data,
        lnbits_explorer_network=local_explorer_network(),
        explorer_url=explorer_url(data, network),
        approved_mempool_endpoints=settings.lnbits_onchain_explorer_urls,
    )


@wallet_router.get("/onchain/config")
async def api_get_config(
    auth: OnchainAuth = Depends(require_onchain_read),
) -> OnchainWalletConfigResponse:
    wallet = await get_onchain_wallet(auth.wallet_id)
    if not wallet:
        raise HTTPException(HTTPStatus.NOT_FOUND, "Wallet does not exist.")
    config = wallet.onchain_config
    network = wallet.onchain_network or "Mainnet"
    data = config.model_dump()
    data["explorer_provider"] = provider_name(config, network)
    data["network"] = network
    return OnchainWalletConfigResponse(
        **data,
        lnbits_explorer_network=local_explorer_network(),
        explorer_url=explorer_url(config, network),
        approved_mempool_endpoints=settings.lnbits_onchain_explorer_urls,
    )
