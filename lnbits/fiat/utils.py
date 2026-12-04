async def verify_wallet_subscription(
    wallet_id: str, provider: str, subscription_id: str
) -> None:
    from lnbits.core.crud.payments import get_successful_incoming_fiat_payments
    from lnbits.core.crud.wallets import add_fiat_subscriptions, get_standalone_wallet

    wallet = await get_standalone_wallet(wallet_id)
    if not wallet:
        raise ValueError("Wallet not found.")
    if subscription_id in wallet.extra.fiat_subscriptions.get(provider, []):
        return

    payments = await get_successful_incoming_fiat_payments(wallet_id, provider)
    ids = {p.fiat_subscription_id for p in payments if p.fiat_subscription_id}
    if ids:
        await add_fiat_subscriptions(wallet_id, provider, ids)
    if subscription_id not in ids:
        raise ValueError("Subscription not found.")
