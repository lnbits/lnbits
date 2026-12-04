async def verify_wallet_subscription(
    wallet_id: str, provider: str, subscription_id: str
) -> None:
    from lnbits.core.crud.wallets import add_fiat_subscriptions, get_standalone_wallet
    from lnbits.core.db import db
    from lnbits.core.models import Payment

    wallet = await get_standalone_wallet(wallet_id)
    if not wallet:
        raise ValueError("Wallet not found.")
    if subscription_id in wallet.extra.fiat_subscriptions.get(provider, []):
        return

    payments = await db.fetchall(
        """SELECT * FROM apipayments WHERE wallet_id = :wallet
           AND fiat_provider = :provider AND amount > 0 AND status = 'success'""",
        {"wallet": wallet_id, "provider": provider},
        Payment,
    )
    ids = {p.fiat_subscription_id for p in payments if p.fiat_subscription_id}
    if ids:
        await add_fiat_subscriptions(wallet_id, provider, ids)
    if subscription_id not in ids:
        raise ValueError("Subscription not found.")
