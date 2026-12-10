import pytest

from lnbits.core.crud.wallets import (
    create_wallet,
    get_wallet_id_by_ln_address,
    update_wallet,
)
from lnbits.core.models.wallets import (
    WalletPermission,
    WalletSharePermission,
    WalletShareStatus,
    WalletType,
)
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost

METHOD = "wallet.get_lightning_address"
PERMISSION = "wallet.create_invoice"


@pytest.mark.anyio
@pytest.mark.parametrize("context", ["user", "websocket", "schedule"])
async def test_lookup_assigns_and_saves_missing_address_in_user_contexts(
    app, from_user, settings, context
):
    settings.lnbits_ln_address_mode = "extension_only"
    settings.lnbits_baseurl = "https://pay.example.com:8443/lnbits/"
    wallet = await create_wallet(user_id=from_user.id)
    assert wallet.lightning_address is None
    settings.lnbits_ln_address_mode = "core_first"
    host = ExtensionAPIHost(
        ExtensionHostAPI("demo", [PERMISSION], user_id=from_user.id, context=context)
    )

    lookup = host.imports()["getLightningAddress"]
    response = await lookup({"walletId": wallet.id})
    local_part, domain = response["lightningAddress"].split("@")
    assert domain == "pay.example.com:8443"
    assert await get_wallet_id_by_ln_address(local_part) == wallet.id
    assert await lookup({"walletId": wallet.id}) == response


@pytest.mark.anyio
async def test_shared_wallet_lookup_returns_existing_source_address(
    app, from_user, to_user, settings
):
    settings.lnbits_baseurl = "https://pay.example.com"
    settings.lnbits_ln_address_mode = "core_first"
    wallet = await create_wallet(user_id=from_user.id)
    assert wallet.lightning_address
    shared = await create_wallet(
        user_id=to_user.id,
        wallet_type=WalletType.LIGHTNING_SHARED,
        shared_wallet_id=wallet.id,
    )
    wallet.extra.shared_with.append(
        WalletSharePermission(
            username="recipient",
            shared_with_wallet_id=shared.id,
            status=WalletShareStatus.APPROVED,
            permissions=[WalletPermission.RECEIVE_PAYMENTS],
        )
    )
    await update_wallet(wallet)
    host = ExtensionAPIHost(ExtensionHostAPI("demo", [PERMISSION], user_id=shared.user))
    assert await host.invoke(METHOD, {"wallet_id": shared.id}) == {
        "lightningAddress": f"{wallet.lightning_address}@pay.example.com"
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "base_url"),
    [
        ("extension_only", "https://pay.example.com"),
        ("core_first", ""),
        ("core_first", "https://["),
        ("core_first", "https://*.example.com"),
        ("core_first", "https://lnbits.localhost/"),
        ("core_first", "http://127.0.0.1:5000/"),
    ],
)
async def test_lookup_returns_null_for_inactive_address_or_unknown_domain(
    app, from_user, settings, mode, base_url
):
    settings.lnbits_ln_address_mode = "core_first"
    wallet = await create_wallet(user_id=from_user.id)
    assert wallet.lightning_address
    settings.lnbits_ln_address_mode = mode
    settings.lnbits_baseurl = base_url
    host = ExtensionAPIHost(ExtensionHostAPI("demo", [PERMISSION], user_id=wallet.user))

    assert await host.invoke("get-lightning-address", {"wallet-id": wallet.id}) == {
        "lightningAddress": None
    }


@pytest.mark.anyio
async def test_lookup_requires_invoice_permission():
    host = ExtensionAPIHost(
        ExtensionHostAPI("demo", ["wallet.create_invoice_public"], user_id="alice")
    )
    with pytest.raises(
        PermissionError, match=r"missing permission 'wallet\.create_invoice'"
    ):
        await host.invoke(METHOD, {"wallet_id": "wallet"})


@pytest.mark.anyio
@pytest.mark.parametrize("context", ["user", "websocket", "schedule", "event"])
async def test_lookup_requires_authenticated_user(context):
    host = ExtensionAPIHost(
        ExtensionHostAPI("demo", [PERMISSION], context=context, owner_id="owner")
    )
    with pytest.raises(PermissionError, match="authenticat"):
        await host.invoke(METHOD, {"wallet_id": "wallet"})


@pytest.mark.anyio
async def test_lookup_rejects_missing_and_other_users_wallets(
    app, from_user, to_wallet
):
    host = ExtensionAPIHost(
        ExtensionHostAPI("demo", [PERMISSION], user_id=from_user.id)
    )
    for wallet_id in ("missing-wallet", to_wallet.id):
        with pytest.raises(PermissionError, match=r"^Not your wallet\.$"):
            await host.invoke(METHOD, {"wallet_id": wallet_id})
