from lnbits.db import Filter, Filters
from lnbits.settings import settings


async def verify_wallet_subscription(
    wallet_id: str, provider: str, subscription_id: str
) -> None:
    from lnbits.core.crud.payments import get_payments
    from lnbits.core.crud.wallets import add_fiat_subscriptions, get_standalone_wallet
    from lnbits.core.models import PaymentFilters

    wallet = await get_standalone_wallet(wallet_id)
    if not wallet:
        raise ValueError("Wallet not found.")
    if subscription_id in wallet.extra.fiat_subscriptions.get(provider, []):
        return

    page_size = 100
    filters = Filters(
        model=PaymentFilters,
        filters=[
            # Ownership requires the stored wallet ID, even for shared wallets.
            Filter.parse_query("wallet_id", [wallet_id], PaymentFilters),
            Filter.parse_query("fiat_provider", [provider], PaymentFilters),
        ],
        sortby="checking_id",
        direction="asc",
        limit=page_size,
    )
    ids: set[str] = set()
    while settings.lnbits_running:
        payments = await get_payments(complete=True, incoming=True, filters=filters)
        ids.update(p.fiat_subscription_id for p in payments if p.fiat_subscription_id)
        if len(payments) < page_size:
            break
        filters.remove_filter_by_field("checking_id")
        filters.filters.append(
            Filter.parse_query(
                "checking_id[gt]", [payments[-1].checking_id], PaymentFilters
            )
        )
    else:
        raise RuntimeError("Subscription lookup interrupted by shutdown.")

    if ids:
        await add_fiat_subscriptions(wallet_id, provider, ids)
    if subscription_id not in ids:
        raise ValueError("Subscription not found.")
