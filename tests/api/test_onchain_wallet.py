import asyncio
import base64
import json
from types import SimpleNamespace
from typing import cast

import httpx
import pytest
from pydantic import SecretStr

from lnbits.core.crud import create_wallet, get_wallet
from lnbits.core.crud import wallets as wallets_crud
from lnbits.core.crud.onchain import get_addresses
from lnbits.core.crud.payments import create_payment
from lnbits.core.crud.wallets import (
    get_onchain_wallet,
    get_total_balance,
    get_wallets,
    update_onchain_wallet_config,
)
from lnbits.core.db import db
from lnbits.core.models import CreatePayment
from lnbits.core.models.onchain import ScanCheckpoint
from lnbits.core.models.wallets import WalletType
from lnbits.core.services import create_user_account, onchain, update_wallet_balance
from lnbits.core.services.blockexplorer import (
    ExplorerRateLimitedError,
    MempoolExplorer,
    mempool_url,
)
from lnbits.core.views import onchain_api, wallet_api
from lnbits.settings import settings
from lnbits.utils.onchain import wallet_descriptor

PHRASE = "abandon " * 11 + "about"


@pytest.fixture
async def onchain_wallet(http_client, monkeypatch, tmp_path):
    user = await create_user_account()
    wallet = await create_wallet(user_id=user.id, wallet_type=WalletType.ONCHAIN)
    stored_wallet = await get_onchain_wallet(wallet.id)
    assert stored_wallet
    config = stored_wallet.onchain_config
    await update_onchain_wallet_config(config, wallet.id, network="Testnet4")
    monkeypatch.setattr(
        settings,
        "lnbits_onchain_master_key",
        SecretStr(base64.b64encode(bytes(range(32))).decode()),
    )
    monkeypatch.setattr(settings, "lnbits_data_folder", str(tmp_path))
    monkeypatch.delenv("WATCHONLY_MASTER_KEY", raising=False)
    monkeypatch.setattr(settings, "lnbits_allow_onchain_payments", True)

    async def confirmed_key(_name):
        return SimpleNamespace(
            value={
                "fingerprint": onchain.key_fingerprint(onchain.read_onchain_key()),
                "backup_confirmed": True,
            }
        )

    monkeypatch.setattr(onchain, "get_settings_field", confirmed_key)
    monkeypatch.setattr(onchain_api, "request_scan", lambda _wallet, **_kwargs: True)
    monkeypatch.setattr(wallet_api, "request_scan", lambda _wallet: None)
    return wallet, user, {"X-API-KEY": wallet.adminkey}


async def add_watch(client, headers, single_path=False):
    descriptor, account_path = wallet_descriptor(PHRASE, "Testnet4")
    if single_path:
        descriptor = descriptor.replace("/{0,1}/*", "/0/*")
    response = await client.post(
        "/api/v1/wallet/onchain",
        headers=headers,
        json={
            "masterpub": descriptor,
            "title": "Hardware reference",
            "network": "Testnet4",
            "meta": {
                "accountPath": account_path,
                "xpub": descriptor.split("]")[1].split("/")[0],
            },
        },
    )
    assert response.status_code == 200, response.text
    assert "user" not in response.json()
    return response.json()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kinds", [("watch", "watch"), ("hot", "hot"), ("hot", "watch")]
)
async def test_one_bitcoin_wallet_per_core_wallet(http_client, onchain_wallet, kinds):
    wallet, user, headers = onchain_wallet
    descriptor, _ = wallet_descriptor(PHRASE, "Testnet4")

    async def setup(kind, api_headers):
        body = {"title": "Bitcoin wallet", "network": "Testnet4"}
        if kind == "watch":
            body["masterpub"] = descriptor
        return await http_client.post(
            "/api/v1/onchain/hot-wallet" if kind == "hot" else "/api/v1/wallet/onchain",
            headers=api_headers,
            json=body,
        )

    results = await asyncio.gather(*(setup(kind, headers) for kind in kinds))
    assert sorted(r.status_code for r in results) == [200, 409]
    rejected = next(r for r in results if r.status_code == 409)
    assert "already configured" in rejected.json()["detail"]
    accounts = await http_client.get(
        "/api/v1/wallet/onchain", headers={"X-API-KEY": wallet.inkey}
    )
    assert accounts.status_code == 200
    account = accounts.json()
    assert account["id"] == wallet.id
    assert not {"adminkey", "inkey", "user", "onchain_encrypted_seed"} & account.keys()
    stored_keys = await db.fetchall(
        """SELECT id FROM wallets WHERE id = :wallet
           AND onchain_encrypted_seed IS NOT NULL""",
        {"wallet": wallet.id},
    )
    assert isinstance(account["onchain_meta"], dict)
    assert isinstance(account["onchain_config"], dict)
    assert "balance_msat" in account
    assert len(stored_keys) == (1 if account["onchain_wallet_kind"] == "hot" else 0)
    for kind in ("hot", "watch"):
        assert (await setup(kind, headers)).status_code == 409

    # Another core wallet can be configured independently.
    other = await create_wallet(user_id=user.id, wallet_type=WalletType.ONCHAIN)
    stored_wallet = await get_onchain_wallet(other.id)
    assert stored_wallet
    config = stored_wallet.onchain_config
    await update_onchain_wallet_config(config, other.id, network="Testnet4")
    assert (await setup(kinds[1], {"X-API-KEY": other.adminkey})).status_code == 200


@pytest.mark.anyio
async def test_onchain_api_ownership_recovery_and_network(http_client, onchain_wallet):
    wallet, user, headers = onchain_wallet
    stored_wallet = await get_onchain_wallet(wallet.id)
    assert stored_wallet and stored_wallet.onchain_wallet_kind is None
    unconfigured = await http_client.get("/api/v1/wallet/onchain", headers=headers)
    assert unconfigured.status_code == 200
    assert unconfigured.json() is None
    addresses = await http_client.get(
        f"/api/v1/onchain/addresses/{wallet.id}", headers=headers
    )
    assert addresses.status_code == 404
    for endpoint in ("/api/v1/wallet/onchain", "/api/v1/onchain/hot-wallet"):
        data = {"title": "Wrong network", "network": "Mainnet"}
        if endpoint == "/api/v1/wallet/onchain":
            data["masterpub"] = wallet_descriptor(PHRASE, "Mainnet")[0]
        rejected = await http_client.post(endpoint, headers=headers, json=data)
        assert rejected.status_code == 400
        assert (
            rejected.json()["detail"]
            == "Bitcoin network does not match this LNbits wallet"
        )
    response = await http_client.post(
        "/api/v1/onchain/hot-wallet",
        headers=headers,
        json={"title": "Server account", "network": "Testnet4"},
    )
    assert response.status_code == 200, response.text
    account = response.json()
    assert account["id"] == wallet.id
    assert not {"adminkey", "inkey", "user", "onchain_encrypted_seed"} & account.keys()
    assert "mnemonic" not in response.text and "encrypted_seed" not in response.text
    account_id = account["id"]
    path = f"/api/v1/onchain/hot-wallet/{account_id}/backup"
    for key in (wallet.inkey, user.wallets[0].adminkey):
        denied = await http_client.post(path, headers={"X-API-KEY": key})
        assert denied.status_code == 403
    other = await create_wallet(user_id=user.id, wallet_type=WalletType.ONCHAIN)
    denied = await http_client.post(path, headers={"X-API-KEY": other.adminkey})
    assert denied.status_code == 404
    export = await http_client.post(path, headers=headers)
    assert export.status_code == 200
    assert export.headers["cache-control"] == "no-store"
    assert len(export.json()["mnemonic"].split()) == 24
    receive = f"/api/v1/onchain/address/{account_id}"
    assert (await http_client.get(receive, headers=headers)).status_code == 409
    confirmed = await http_client.post(path + "/confirm", headers=headers)
    assert confirmed.status_code == 200
    assert "user" not in confirmed.json()
    responses = await asyncio.gather(
        *(
            http_client.get(receive, headers={"X-API-KEY": wallet.inkey})
            for _ in range(5)
        )
    )
    addresses = []
    for response in responses:
        if response.status_code == 200:
            addresses.append(response)
        else:
            assert response.status_code == 400, response.text
            assert response.json()["detail"] == "Another process changed the wallet"
    assert addresses
    assert len({r.json()["address"] for r in addresses}) == len(addresses)
    wrong_network = await http_client.put(
        "/api/v1/wallet/onchain/config",
        headers=headers,
        params={"network": "Mainnet"},
        json={},
    )
    assert wrong_network.status_code == 409
    foreign = await http_client.get(
        f"/api/v1/onchain/addresses/{account_id}", headers={"X-API-KEY": other.inkey}
    )
    assert foreign.status_code == 404
    unowned = await http_client.get(
        "/api/v1/wallet/onchain?network=Testnet4", headers={"X-API-KEY": other.inkey}
    )
    assert unowned.status_code == 200
    assert unowned.json() is None
    wrong_network = await http_client.get(
        "/api/v1/wallet/onchain?network=Mainnet", headers=headers
    )
    assert wrong_network.status_code == 200
    assert wrong_network.json() is None
    address = addresses[0].json()
    forged = await http_client.put(
        f"/api/v1/onchain/address/{address['id']}",
        headers=headers,
        json={"amount": 99999999},
    )
    assert forged.status_code == 400
    loaded_wallet = await get_wallet(wallet.id)
    assert loaded_wallet
    assert loaded_wallet.balance_msat == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("issued", "last_used", "expected"),
    [(0, None, 0), (1, 0, 1), (1, 19, 20), (2, 0, 2)],
)
async def test_fresh_onchain_address_skips_used_and_reserved_indexes(
    http_client, onchain_wallet, issued, last_used, expected
):
    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    path = f"/api/v1/onchain/address/{wallet.id}"
    for _ in range(issued):
        assert (await http_client.get(path, headers=headers)).status_code == 200

    # Change addresses must not advance the receiving-address counter.
    await db.execute(
        """UPDATE onchain_addresses SET has_activity = true
        WHERE walet_id = :wallet AND (
            (branch_index = 1 AND address_index = 4)
            OR (branch_index = 0 AND address_index = :last_used)
        )""",
        {"wallet": wallet.id, "last_used": last_used},
    )
    fresh = await http_client.get(path, headers=headers)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["address_index"] == expected
    assert fresh.json()["branch_index"] == 0
    following = await http_client.get(path, headers=headers)
    assert following.status_code == 200, following.text
    assert following.json()["address_index"] == expected + 1
    assert following.json()["address"] != fresh.json()["address"]


@pytest.mark.anyio
async def test_fresh_onchain_address_rejects_changed_counter(
    http_client, onchain_wallet, monkeypatch
):
    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    get_wallet = onchain.get_onchain_wallet
    interleaved = False

    async def read_wallet(wallet_id, conn=None):
        nonlocal interleaved
        stored = await get_wallet(wallet_id, conn=conn)
        if not interleaved:
            interleaved = True
            # Simulate another process reserving index 0 after our read.
            await (conn or db).execute(
                "UPDATE wallets SET onchain_address_no = 0 WHERE id = :id",
                {"id": wallet_id},
            )
        return stored

    monkeypatch.setattr(onchain, "get_onchain_wallet", read_wallet)
    fresh = await http_client.get(
        f"/api/v1/onchain/address/{wallet.id}", headers=headers
    )
    assert fresh.status_code == 400, fresh.text
    assert fresh.json()["detail"] == "Another process changed the wallet"
    stored = await get_wallet(wallet.id)
    assert stored and stored.onchain_address_no == 0


@pytest.mark.anyio
async def test_onchain_address_crud_reuses_connection(http_client, onchain_wallet):
    from lnbits.core.crud import onchain as onchain_crud
    from lnbits.core.models.onchain import Snapshot

    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)

    async def use_connection():
        async with db.connect() as conn:
            await conn.execute(
                "UPDATE wallets SET onchain_address_no = 19 WHERE id = :id",
                {"id": wallet.id},
            )
            # Exercise address creation as well as reads within the same connection.
            fresh = await onchain.get_fresh_address(wallet.id, conn=conn)
            assert fresh and fresh.address_index == 20
            found = await onchain_crud.get_address(fresh.address, conn=conn)
            assert found and found.address == fresh.address
            assert await onchain_crud.get_address_by_id(fresh.id, conn=conn) == fresh
            assert (
                await onchain_crud.get_address_at_index(wallet.id, 0, 20, conn=conn)
                == fresh
            )
            created = await onchain_crud.create_fresh_addresses(
                wallet.id, 21, 23, conn=conn
            )
            assert [address.address_index for address in created] == [21, 22]
            assert fresh in await onchain_crud.get_addresses(wallet.id, conn=conn)
            assert (
                await onchain_crud.get_last_used_address_index(wallet.id, conn=conn)
                == -1
            )

            fresh.note = "Reserved address"
            await onchain_crud.update_address(fresh, conn=conn)
            assert await onchain_crud.get_address_by_id(fresh.id, conn=conn) == fresh
            snapshot = Snapshot(
                address_id=fresh.id,
                transactions=[{"txid": "test-transaction"}],
                utxos=[],
                checked_at=42,
            )
            await onchain_crud.update_address_snapshot(snapshot, 100, conn=conn)
            assert (
                await onchain_crud.get_address_snapshot(fresh.id, conn=conn) == snapshot
            )
            assert await onchain_crud.get_wallet_snapshots(wallet.id, conn=conn) == [
                snapshot
            ]
            assert (
                await onchain_crud.get_last_used_address_index(wallet.id, conn=conn)
                == 20
            )

    await asyncio.wait_for(use_connection(), 5)


@pytest.mark.anyio
async def test_onchain_isolated_from_lightning_ledger(http_client, onchain_wallet):
    wallet, _, headers = onchain_wallet
    for amount in (1000, -1000):
        with pytest.raises(ValueError, match="blockchain"):
            await update_wallet_balance(wallet, amount)
        with pytest.raises(ValueError, match="Lightning ledger"):
            await create_payment(
                checking_id="onchain-forgery",
                data=CreatePayment(
                    wallet_id=wallet.id,
                    payment_hash="f" * 64,
                    amount_msat=amount,
                    bolt11="not-an-invoice",
                    memo="test",
                ),
            )
    invoice = await http_client.post(
        "/api/v1/payments",
        headers=headers,
        json={"out": False, "amount": 100, "memo": "Must fail"},
    )
    assert invoice.status_code >= 400
    assert not wallet.can_send_payments
    assert wallet.withdrawable_balance == 0


def chain_fixture(address):
    txid = "a" * 64
    tx = {
        "txid": txid,
        "vin": [{"prevout": None}],
        "vout": [{"value": 100000, "scriptpubkey_address": address}],
        "fee": 100,
        "status": {
            "confirmed": True,
            "block_time": 1700000000,
            "block_height": 100,
            "block_hash": "b" * 64,
        },
    }
    coin = {"txid": txid, "vout": 0, "value": 100000, "status": tx["status"]}
    return tx, coin


@pytest.mark.anyio
@pytest.mark.parametrize("single_path", [False, True])
async def test_onchain_scan_persists_and_hydrates_without_lightning_credit(
    http_client, onchain_wallet, monkeypatch, single_path
):
    wallet, user, headers = onchain_wallet
    account = await add_watch(http_client, headers, single_path)
    addresses = await get_addresses(account["id"])
    funded = addresses[0].address
    tx, coin = chain_fixture(funded)
    fail = False
    empty = False
    paths = []

    def explorer(request):
        paths.append(request.url.path)
        if fail:
            return httpx.Response(503)
        if request.url.path.endswith("/blocks/tip/height"):
            return httpx.Response(200, text="100")
        if "/block-height/" in request.url.path:
            return httpx.Response(200, text=("c" if empty else "b") * 64)
        values = []
        if funded in request.url.path and not empty:
            values = [coin] if request.url.path.endswith("/utxo") else [tx]
        return httpx.Response(200, json=values)

    monkeypatch.setattr(
        onchain,
        "explorer_client",
        lambda config, network: MempoolExplorer(
            config,
            network,
            httpx.AsyncClient(
                base_url=mempool_url(config, network) + "/",
                transport=httpx.MockTransport(explorer),
            ),
        ),
    )
    baseline = await get_total_balance()
    await onchain.scan_wallet(wallet.id)
    state = await onchain.get_wallet_state(wallet.id)
    assert state["balance_sat"] == 100000
    assert state["error"] is None and not state["scanning"]
    stored = await get_onchain_wallet(wallet.id)
    assert stored and stored.onchain_meta.sync_checkpoint
    checkpoint = stored.onchain_meta.sync_checkpoint
    assert checkpoint.height == 100 and checkpoint.block_hash == "b" * 64
    assert all(path.startswith("/testnet4/api/") for path in paths)
    loaded_wallet = await get_wallet(wallet.id)
    assert loaded_wallet
    assert loaded_wallet.balance_msat == 100000000
    response = await http_client.get(
        "/api/v1/wallet/onchain", headers={"X-API-KEY": wallet.inkey}
    )
    assert response.status_code == 200
    assert response.json()["balance_msat"] == 100000000
    assert not {"adminkey", "inkey", "onchain_encrypted_seed"} & response.json().keys()
    assert (
        next(w for w in await get_wallets(user.id) if w.id == wallet.id).balance_msat
        == 100000000
    )
    assert await get_total_balance() == baseline
    first_snapshot = next(s for s in state["snapshots"] if s.transactions)
    seen = first_snapshot.transactions[0]["first_seen"]
    await onchain.scan_wallet(wallet.id)
    refreshed = await onchain.get_wallet_state(wallet.id)
    assert (
        next(s for s in refreshed["snapshots"] if s.transactions).transactions[0][
            "first_seen"
        ]
        == seen
    )
    fail = True
    await onchain.scan_wallet(wallet.id)
    failed = await onchain.get_wallet_state(wallet.id)
    assert failed["error"] and failed["balance_sat"] == 100000
    assert any(s.transactions for s in failed["snapshots"])
    stored = await get_onchain_wallet(wallet.id)
    assert stored and stored.onchain_meta.sync_checkpoint == checkpoint
    fail = False
    empty = True
    await onchain.scan_wallet(wallet.id)
    replaced = await onchain.get_wallet_state(wallet.id)
    assert replaced["balance_sat"] == 0 and replaced["error"] is None
    assert not any(s.transactions for s in replaced["snapshots"])
    stored = await get_onchain_wallet(wallet.id)
    assert stored and stored.onchain_meta.sync_checkpoint
    assert stored.onchain_meta.sync_checkpoint.block_hash == "c" * 64


@pytest.mark.anyio
@pytest.mark.parametrize(
    "outcome", ["success", "failure", "reorg_before", "reorg_during"]
)
async def test_scan_checkpoint_advances_only_after_complete_stable_scan(
    http_client, onchain_wallet, monkeypatch, outcome
):
    from unittest.mock import AsyncMock

    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    previous = ScanCheckpoint(height=100, block_hash=f"{100:064x}")
    tip = ScanCheckpoint(height=101, block_hash=f"{101:064x}")
    provider = AsyncMock(spec=MempoolExplorer)
    provider.__aenter__.return_value = provider
    provider.checkpoint.return_value = previous
    provider.block_hash.side_effect = lambda height: f"{height:064x}"
    provider.history.return_value = []
    provider.utxos.return_value = []
    monkeypatch.setattr(onchain, "explorer_client", lambda *_args: provider)

    await onchain.scan_wallet(wallet.id)
    provider.history.reset_mock()
    provider.checkpoint.return_value = tip
    if outcome == "failure":
        provider.utxos.side_effect = [[], TimeoutError()]
    elif outcome == "reorg_before":
        provider.block_hash.side_effect = lambda height: (
            "c" * 64 if height == previous.height else tip.block_hash
        )
    elif outcome == "reorg_during":
        provider.block_hash.side_effect = lambda height: (
            "c" * 64 if height == tip.height else previous.block_hash
        )

    await onchain.scan_wallet(wallet.id)
    stored = await get_onchain_wallet(wallet.id)
    assert stored
    failed = outcome in {"failure", "reorg_during"}
    assert bool(stored.onchain_meta.sync_error) == failed
    assert stored.onchain_meta.sync_checkpoint == (previous if failed else tip)
    assert provider.history.await_count >= 2
    assert all(
        call.kwargs["checkpoint"] == (None if outcome == "reorg_before" else previous)
        for call in provider.history.await_args_list
    )
    if failed:
        provider.history.reset_mock()
        provider.utxos.side_effect = None
        provider.block_hash.side_effect = lambda height: f"{height:064x}"
        await onchain.scan_wallet(wallet.id)
        recovered = await get_onchain_wallet(wallet.id)
        assert recovered and recovered.onchain_meta.sync_error is None
        assert recovered.onchain_meta.sync_checkpoint == tip
        assert all(
            call.kwargs["checkpoint"] is None
            for call in provider.history.await_args_list
        )


@pytest.mark.anyio
async def test_rate_limited_scan_cools_down_and_reports_message(
    http_client, onchain_wallet, monkeypatch
):
    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    now = 1000
    monkeypatch.setattr(onchain, "time", SimpleNamespace(time=lambda: now))
    scans = []

    async def rate_limited(wallet_id):
        scans.append(wallet_id)
        raise ExplorerRateLimitedError()

    monkeypatch.setattr(onchain, "_scan", rate_limited)
    await onchain.scan_wallet(wallet.id)
    assert scans == [wallet.id]
    state = await onchain.get_wallet_state(wallet.id)
    assert state["error"] == onchain.SCAN_RATE_LIMIT_ERROR
    assert not state["sync_due"]
    stored = await get_onchain_wallet(wallet.id)
    assert stored and stored.onchain_meta.sync_rate_limited_at == now

    # Neither conditional nor explicit refreshes hammer the explorer meanwhile.
    now += onchain.SCAN_RATE_LIMIT_DELAY - 1
    await onchain.scan_wallet(wallet.id, max_age=0)
    await onchain.scan_wallet(wallet.id)
    assert scans == [wallet.id]

    now += 1
    await onchain.scan_wallet(wallet.id)
    assert scans == [wallet.id, wallet.id]


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["mempool", "lnbits"])
@pytest.mark.parametrize(
    "checked_at,failed_at,error,lease,now,due",
    [
        (0, 0, None, 0, 1000, True),
        (1000, 0, None, 0, 1119, False),
        (1000, 0, None, 0, 1120, False),
        (1000, 0, None, 0, 1121, True),
        (0, 1000, "Failed", 0, 1059, False),
        (0, 1000, "Failed", 0, 1060, True),
        (500, 1000, "Failed", 0, 1059, False),
        (1000, 1000, "Failed", 0, 1060, True),
        (0, 0, None, 2000, 1000, False),
    ],
)
async def test_onchain_conditional_sync_policy(
    http_client,
    onchain_wallet,
    monkeypatch,
    provider,
    checked_at,
    failed_at,
    error,
    lease,
    now,
    due,
):
    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    stored = await get_onchain_wallet(wallet.id)
    assert stored
    stored.onchain_config.explorer_provider = provider
    await update_onchain_wallet_config(stored.onchain_config, wallet.id)
    meta = stored.onchain_meta.model_dump()
    meta.update(sync_checked_at=checked_at, sync_failed_at=failed_at, sync_error=error)
    await db.execute(
        "UPDATE wallets SET onchain_meta = :meta, onchain_sync_lease_until = :lease "
        "WHERE id = :id",
        {"id": wallet.id, "meta": json.dumps(meta), "lease": lease},
    )
    monkeypatch.setattr(onchain, "time", SimpleNamespace(time=lambda: now))
    requests = []

    def request(wallet_id, *, if_needed=False):
        requests.append((wallet_id, if_needed))
        return True

    monkeypatch.setattr(onchain_api, "request_scan", request)
    state = await http_client.get("/api/v1/onchain/state", headers=headers)
    assert state.json()["sync_due"] is due
    response = await http_client.post(
        "/api/v1/onchain/sync?if_needed=true", headers=headers
    )
    assert response.status_code == 202
    assert response.json() == {"scheduled": due}
    assert requests == ([(wallet.id, True)] if due else [])
    response = await http_client.post("/api/v1/onchain/sync", headers=headers)
    assert response.json() == {"scheduled": True}
    assert requests[-1] == (wallet.id, False)


@pytest.mark.anyio
async def test_onchain_conditional_scan_rechecks_after_queue_and_lease_race(
    http_client, onchain_wallet, monkeypatch
):
    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    now = 1000
    monkeypatch.setattr(onchain, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(wallets_crud, "time", lambda: now)
    scans = []

    async def scan(wallet_id):
        scans.append(wallet_id)

    monkeypatch.setattr(onchain, "_scan", scan)
    await asyncio.gather(
        onchain.scan_wallet(wallet.id, max_age=120),
        onchain.scan_wallet(wallet.id, max_age=120),
    )
    assert scans == [wallet.id]
    now = 1121
    slots = asyncio.Semaphore(0)
    monkeypatch.setattr(onchain, "SCAN_SLOTS", slots)
    pending = asyncio.create_task(onchain.scan_wallet(wallet.id, max_age=120))
    try:
        # A scan completed by another worker while this request waits for a slot.
        await wallets_crud.acquire_onchain_scan_lease(wallet.id, 2000, now)
        await onchain._finish_scan(wallet.id, 2000, None)
    finally:
        slots.release()
        await pending
    assert scans == [wallet.id]

    now = 1242
    acquire = wallets_crud.acquire_onchain_scan_lease

    async def completed_before_acquire(wallet_id, lease, timestamp, **kwargs):
        await acquire(wallet_id, 2000, timestamp)
        await onchain._finish_scan(wallet_id, 2000, None)
        return await acquire(wallet_id, lease, timestamp, **kwargs)

    monkeypatch.setattr(onchain, "acquire_onchain_scan_lease", completed_before_acquire)
    await onchain.scan_wallet(wallet.id, max_age=120)
    assert scans == [wallet.id]


@pytest.mark.anyio
async def test_onchain_failure_cooldown_and_explicit_refresh(
    http_client, onchain_wallet, monkeypatch
):
    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    now = 1000
    monkeypatch.setattr(onchain, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(wallets_crud, "time", lambda: now)
    scans = []
    fail = True

    async def scan(wallet_id):
        scans.append(wallet_id)
        if fail:
            raise ValueError("Explorer unavailable")

    monkeypatch.setattr(onchain, "_scan", scan)
    await onchain.scan_wallet(wallet.id, max_age=120)
    now = 1059
    await onchain.scan_wallet(wallet.id, max_age=120)
    await onchain.scan_wallet(wallet.id, max_age=0)
    assert len(scans) == 1
    now = 1060
    await onchain.scan_wallet(wallet.id, max_age=120)
    assert len(scans) == 2
    fail = False
    now = 1061
    await onchain.scan_wallet(wallet.id)
    assert len(scans) == 3
    stored = await get_onchain_wallet(wallet.id)
    assert stored
    assert stored.onchain_meta.sync_checked_at == now
    assert stored.onchain_meta.sync_failed_at == 0
    assert stored.onchain_meta.sync_error is None


@pytest.mark.anyio
async def test_onchain_scan_lease_does_not_block_wallet_creation(
    http_client, onchain_wallet, monkeypatch
):
    wallet, user, headers = onchain_wallet
    await add_watch(http_client, headers)
    started, finish = asyncio.Event(), asyncio.Event()
    count = 0

    async def blocked(_wallet):
        nonlocal count
        count += 1
        started.set()
        await finish.wait()

    monkeypatch.setattr(onchain, "_scan", blocked)
    task = asyncio.create_task(onchain.scan_wallet(wallet.id))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(onchain.scan_wallet(wallet.id), 2)
        assert count == 1
        state = await onchain.get_wallet_state(wallet.id)
        assert state["scanning"]
        other = await asyncio.wait_for(
            create_wallet(user_id=user.id, wallet_type=WalletType.ONCHAIN), 5
        )
        stored_wallet = await get_onchain_wallet(other.id)
        assert stored_wallet
        config = stored_wallet.onchain_config
        await update_onchain_wallet_config(config, other.id, network="Testnet4")
        await asyncio.wait_for(add_watch(http_client, {"X-API-KEY": other.adminkey}), 5)
    finally:
        finish.set()
        await task


@pytest.mark.anyio
async def test_onchain_disabled_signing_keeps_recovery(
    http_client, onchain_wallet, monkeypatch
):
    _, _, headers = onchain_wallet
    created = await http_client.post(
        "/api/v1/onchain/hot-wallet",
        headers=headers,
        json={"title": "Recovery", "network": "Testnet4"},
    )
    assert created.status_code == 200
    monkeypatch.setattr(settings, "lnbits_allow_onchain_payments", False)
    assert (
        await http_client.post(
            "/api/v1/onchain/hot-wallet",
            headers=headers,
            json={"title": "Disabled", "network": "Testnet4"},
        )
    ).status_code == 503
    account_id = created.json()["id"]
    backup = await http_client.post(
        f"/api/v1/onchain/hot-wallet/{account_id}/backup", headers=headers
    )
    assert backup.status_code == 200
    assert len(backup.json()["mnemonic"].split()) == 24


@pytest.mark.anyio
async def test_onchain_core_creation_currency_and_read_balance(
    http_client, onchain_wallet
):
    _, user, _ = onchain_wallet
    created = await http_client.post(
        f"/api/v1/wallet?usr={user.id}",
        json={
            "name": "Bitcoin savings",
            "wallet_type": "onchain",
            "onchain_network": "Testnet4",
        },
    )
    assert created.status_code == 200, created.text
    wallet = created.json()
    assert wallet["wallet_type"] == "onchain"
    assert wallet["onchain_network"] == "Testnet4"
    assert wallet["extra"]["icon"] == "currency_bitcoin"
    assert wallet["lightning_address"] is None
    stored_wallet = await get_wallet(wallet["id"])
    assert stored_wallet is not None
    assert stored_wallet.onchain_network == "Testnet4"
    headers = {"X-API-KEY": wallet["adminkey"]}
    changed = await http_client.patch(
        "/api/v1/wallet", headers=headers, json={"currency": "EUR", "pinned": True}
    )
    assert changed.status_code == 200
    assert changed.json()["currency"] == "EUR"
    assert changed.json()["extra"]["pinned"]
    stored_wallet = await get_wallet(wallet["id"])
    assert stored_wallet is not None
    assert stored_wallet.onchain_network == "Testnet4"
    assert (
        await http_client.get("/api/v1/wallet", headers={"X-API-KEY": wallet["inkey"]})
    ).json()["balance"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("script_type", ["p2pkh", "p2sh", "p2wpkh", "p2tr"])
@pytest.mark.parametrize("restore", [False, True])
async def test_onchain_hot_wallet_custom_path(
    http_client, onchain_wallet, script_type, restore
):
    wallet, _, headers = onchain_wallet
    created = await http_client.post(
        "/api/v1/onchain/hot-wallet",
        headers={
            **headers,
            **({"X-Onchain-Recovery-Phrase": PHRASE} if restore else {}),
        },
        json={
            "title": "Custom account",
            "network": "Testnet4",
            "script_type": script_type,
            "account_path": "m/100h/7/3H",
        },
    )
    assert created.status_code == 200, created.text
    meta = created.json()["onchain_meta"]
    assert meta["accountPath"] == "m/100'/7/3'"
    assert meta["script_type"] == script_type
    stored = await get_onchain_wallet(wallet.id)
    assert stored and stored.onchain_meta.model_dump() == meta
    backup = await http_client.post(
        f"/api/v1/onchain/hot-wallet/{wallet.id}/backup", headers=headers
    )
    assert backup.status_code == 200
    assert backup.json()["path"] == meta["accountPath"]
    phrase = backup.json()["mnemonic"]
    if restore:
        assert phrase == PHRASE
    else:
        assert len(phrase.split()) == 24
    assert (
        meta["masterpub"]
        == wallet_descriptor(phrase, "Testnet4", script_type, meta["accountPath"])[0]
    )
    assert await get_addresses(wallet.id)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fields",
    [
        {"account_path": "m/84'/1'/0'/0/0"},
        {"account_path": "m/84'/1'/2147483648'"},
        {"script_type": "p2wsh"},
    ],
)
async def test_onchain_hot_wallet_invalid_derivation(
    http_client, onchain_wallet, fields
):
    wallet, _, headers = onchain_wallet
    response = await http_client.post(
        "/api/v1/onchain/hot-wallet",
        headers=headers,
        json={"title": "Invalid", "network": "Testnet4", **fields},
    )
    assert response.status_code == 400
    assert response.json()["detail"][0]["loc"][-1] in fields
    stored = await get_onchain_wallet(wallet.id)
    assert stored and stored.onchain_wallet_kind is None
    assert not await get_addresses(wallet.id)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "script_type,account_path",
    [
        ("p2wpkh", None),
        ("p2pkh", "m/44'/1'/7'"),
        ("p2sh", "m/49'/1'/7'"),
        ("p2wpkh", "m/84'/1'/7'"),
        ("p2tr", "m/86'/1'/7'"),
    ],
)
async def test_onchain_signing_preflight_rejects_spent_coin(
    http_client, onchain_wallet, monkeypatch, script_type, account_path
):
    from tests.unit.onchain.test_hot_wallet import wallet_and_payment

    wallet, _, headers = onchain_wallet
    created = await http_client.post(
        "/api/v1/onchain/hot-wallet",
        headers={**headers, "X-Onchain-Recovery-Phrase": PHRASE},
        json={
            "title": "Restored signing account",
            "network": "Testnet4",
            "script_type": script_type,
            "account_path": account_path,
        },
    )
    assert created.status_code == 200
    account = created.json()
    backup = f"/api/v1/onchain/hot-wallet/{account['id']}/backup"
    assert (await http_client.post(backup, headers=headers)).json()[
        "mnemonic"
    ] == PHRASE
    assert (
        await http_client.post(backup + "/confirm", headers=headers)
    ).status_code == 200
    _, payment = wallet_and_payment(script_type=script_type, account_path=account_path)
    for inp in payment.transaction.inputs:
        inp.wallet = account["id"]
    for output in payment.transaction.outputs:
        if output.wallet:
            output.wallet = account["id"]
    coin = payment.transaction.inputs[0]
    spent = True

    def explorer(_request):
        return httpx.Response(
            200,
            json=(
                []
                if spent
                else [{"txid": coin.tx_id, "vout": coin.vout, "value": coin.amount}]
            ),
        )

    monkeypatch.setattr(
        onchain_api,
        "explorer_client",
        lambda config, network: MempoolExplorer(
            config,
            network,
            httpx.AsyncClient(
                base_url="https://explorer.test/",
                transport=httpx.MockTransport(explorer),
            ),
        ),
    )
    path = f"/api/v1/onchain/hot-wallet/{account['id']}/sign"
    rejected = await http_client.post(path, headers=headers, json=payment.model_dump())
    assert rejected.status_code == 400
    spent = False
    signed = await http_client.post(path, headers=headers, json=payment.model_dump())
    assert signed.status_code == 200, signed.text
    assert signed.json()["tx_hex"]
    assert signed.headers["cache-control"] == "no-store"
    loaded_wallet = await get_wallet(wallet.id)
    assert loaded_wallet
    assert loaded_wallet.balance_msat == 0


@pytest.mark.anyio
async def test_onchain_wallet_deleted_filter(onchain_wallet):
    from lnbits.core.crud.wallets import delete_wallet

    wallet, user, _ = onchain_wallet
    active = await get_onchain_wallet(wallet.id)
    assert active and not active.deleted
    assert await get_onchain_wallet(wallet.id, deleted=True) is None
    assert await get_onchain_wallet(wallet.id, deleted=None) == active

    await delete_wallet(user.id, wallet.id)
    assert await get_onchain_wallet(wallet.id) is None
    deleted = await get_onchain_wallet(wallet.id, deleted=True)
    assert deleted and deleted.deleted
    assert await get_onchain_wallet(wallet.id, deleted=None) == deleted

    async with db.connect() as conn:
        assert (
            await asyncio.wait_for(get_onchain_wallet(wallet.id, True, conn), 5)
            == deleted
        )
        assert (
            await asyncio.wait_for(get_onchain_wallet(wallet.id, conn=conn), 5) is None
        )


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["watch", "hot"])
async def test_onchain_wallet_crud_reuses_connection(onchain_wallet, kind):
    from lnbits.core.crud.wallets import (
        WalletAlreadyConfiguredError,
        clear_onchain_wallet_data,
        init_onchain_wallet_state,
        update_onchain_backup_confirmation,
    )

    wallet, _, _ = onchain_wallet
    stored_wallet = await get_onchain_wallet(wallet.id)
    assert stored_wallet
    stored_wallet.onchain_wallet_kind = kind
    stored_wallet.onchain_meta.masterpub, _ = wallet_descriptor(PHRASE, "Testnet4")
    config = stored_wallet.onchain_config
    config.sats_denominated = False

    async def use_connection():
        async with db.connect() as conn:
            await update_onchain_wallet_config(config, wallet.id, conn=conn)
            initialized = await init_onchain_wallet_state(stored_wallet, conn=conn)
            assert initialized.onchain_wallet_kind == kind
            assert not initialized.onchain_config.sats_denominated
            with pytest.raises(WalletAlreadyConfiguredError):
                await init_onchain_wallet_state(stored_wallet, conn=conn)

            initialized.onchain_meta.backup_confirmed = True
            updated = await update_onchain_backup_confirmation(initialized, conn=conn)
            assert updated.onchain_meta.backup_confirmed == (kind == "hot")
            await conn.execute(
                "UPDATE wallets SET onchain_sync_lease_until = 100 WHERE id = :id",
                {"id": wallet.id},
            )
            await onchain._finish_scan(wallet.id, 100, None, conn=conn)
            scanned = await get_onchain_wallet(wallet.id, conn=conn)
            assert scanned and scanned.onchain_meta.sync_checked_at > 0
            assert scanned.onchain_meta.backup_confirmed == (kind == "hot")
            if kind == "hot":
                with pytest.raises(
                    ValueError, match="Onchain wallet cannot be removed"
                ):
                    await clear_onchain_wallet_data(wallet.id, conn=conn)
            else:
                await clear_onchain_wallet_data(wallet.id, conn=conn)
                cleared = await get_onchain_wallet(wallet.id, conn=conn)
                assert cleared and cleared.onchain_wallet_kind is None

    await asyncio.wait_for(use_connection(), 5)


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup", ["force", "deleted", "unused"])
async def test_onchain_permanent_cleanup_allows_deletion(
    http_client, onchain_wallet, cleanup
):
    from lnbits.core.crud.users import delete_account, get_account
    from lnbits.core.crud.wallets import (
        delete_unused_wallets,
        delete_wallet,
        force_delete_wallet,
        remove_deleted_wallets,
    )

    wallet, user, headers = onchain_wallet
    await add_watch(http_client, headers)
    await delete_account(user.id)
    assert await get_account(user.id) is None
    assert await get_wallet(wallet.id)
    if cleanup == "force":
        await force_delete_wallet(wallet.id)
    elif cleanup == "deleted":
        await delete_wallet(user.id, wallet.id)
        await remove_deleted_wallets()
    else:
        await db.execute(
            f"""UPDATE wallets
            SET created_at = {db.timestamp_placeholder('created')},
                updated_at = NULL WHERE id = :id""",  # noqa: S608
            {"id": wallet.id, "created": 0},
        )
        await delete_unused_wallets(60)
    assert await get_wallet(wallet.id, deleted=None) is None


@pytest.mark.anyio
async def test_onchain_explorer_selection_defaults_and_persists(
    http_client, onchain_wallet, monkeypatch
):
    wallet, _, headers = onchain_wallet
    path = "/api/v1/wallet/onchain/config"
    monkeypatch.setattr(settings, "lnbits_blockexplorer_enabled", True)
    monkeypatch.setattr(settings, "lnbits_blockexplorer_network", "test4")
    config = (await http_client.get(path, headers=headers)).json()
    assert config["explorer_provider"] == "lnbits"
    assert config["explorer_url"] == "/blockexplorer"
    assert config["lnbits_explorer_network"] == "Testnet4"
    assert config["approved_mempool_endpoints"] == ["https://mempool.space"]
    config.update(
        explorer_provider="mempool", mempool_endpoint="https://example.com/testnet4"
    )
    for params in ({}, {"network": "Regtest"}):
        invalid = await http_client.put(
            path, headers=headers, params=params, json=config
        )
        assert invalid.status_code == 400
        assert invalid.json()["detail"][0]["loc"] == ["query", "network"]
    params = {"network": config.pop("network")}
    forbidden = await http_client.put(
        path, headers={"X-API-KEY": wallet.inkey}, params=params, json=config
    )
    assert forbidden.status_code == 403
    rejected = await http_client.put(path, headers=headers, params=params, json=config)
    assert rejected.status_code == 400
    assert "not approved" in rejected.json()["detail"]
    monkeypatch.setattr(
        settings, "lnbits_onchain_explorer_urls", ["https://example.com/testnet4"]
    )
    saved = await http_client.put(path, headers=headers, params=params, json=config)
    assert saved.status_code == 200, saved.text
    assert saved.json()["network"] == "Testnet4"
    loaded = (await http_client.get(path, headers=headers)).json()
    assert loaded["network"] == "Testnet4"
    assert loaded["explorer_provider"] == "mempool"
    assert loaded["explorer_url"] == "https://example.com/testnet4"
    assert loaded["mempool_endpoint"] == "https://example.com/testnet4"
    # An explicit user choice stays selected even when LNbits is available.
    stored_wallet = await get_onchain_wallet(wallet.id)
    assert stored_wallet
    assert stored_wallet.onchain_config.explorer_provider == "mempool"
    config["explorer_provider"] = "lnbits"
    monkeypatch.setattr(settings, "lnbits_blockexplorer_network", "main")
    rejected = await http_client.put(path, headers=headers, params=params, json=config)
    assert rejected.status_code == 400
    monkeypatch.setattr(settings, "lnbits_blockexplorer_enabled", False)
    rejected = await http_client.put(path, headers=headers, params=params, json=config)
    assert rejected.status_code == 400


@pytest.mark.anyio
async def test_saved_unapproved_explorer_is_blocked_and_can_be_replaced(
    http_client, onchain_wallet, monkeypatch
):
    from lnbits.core.services import blockexplorer

    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    stored = await get_onchain_wallet(wallet.id)
    assert stored
    stored.onchain_config.explorer_provider = "mempool"
    stored.onchain_config.mempool_endpoint = "http://127.0.0.1:3006"
    # Simulate a configuration saved before the approval requirement existed.
    await update_onchain_wallet_config(stored.onchain_config, wallet.id)

    def unexpected_client(**_kwargs):
        pytest.fail("Saved unapproved explorers must not create an HTTP client")

    monkeypatch.setattr(blockexplorer.httpx, "AsyncClient", unexpected_client)
    path = "/api/v1/wallet/onchain/config"
    config_response = await http_client.get(path, headers=headers)
    assert config_response.status_code == 200
    config = config_response.json()
    assert config["mempool_endpoint"] == "http://127.0.0.1:3006"
    assert config["explorer_provider"] == "mempool"
    assert config["approved_mempool_endpoints"] == ["https://mempool.space"]
    for method, url, kwargs in [
        ("GET", "/api/v1/onchain/fees", {}),
        ("GET", "/api/v1/onchain/tx/" + "a" * 64 + "/hex", {}),
        ("POST", "/api/v1/onchain/tx", {"json": {"tx_hex": "deadbeef"}}),
    ]:
        response = await http_client.request(method, url, headers=headers, **kwargs)
        assert response.status_code == 403
        assert "not approved" in response.json()["detail"]
        assert "127.0.0.1" not in response.json()["detail"]

    await onchain.scan_wallet(wallet.id)
    stored = await get_onchain_wallet(wallet.id)
    assert stored and "not approved" in (stored.onchain_meta.sync_error or "")
    assert stored.onchain_config.mempool_endpoint == "http://127.0.0.1:3006"

    # A wallet owner cannot approve a URL by changing the returned choices.
    config["approved_mempool_endpoints"] = [config["mempool_endpoint"]]
    rejected = await http_client.put(
        path, headers=headers, params={"network": "Testnet4"}, json=config
    )
    assert rejected.status_code == 400
    assert settings.lnbits_onchain_explorer_urls == ["https://mempool.space"]

    config["mempool_endpoint"] = "https://mempool.space"
    saved = await http_client.put(
        path, headers=headers, params={"network": "Testnet4"}, json=config
    )
    assert saved.status_code == 200
    assert saved.json()["explorer_url"] == "https://mempool.space/testnet4"


@pytest.mark.anyio
async def test_onchain_local_explorer_used_for_fees_raw_tx_and_broadcast(
    http_client, onchain_wallet, monkeypatch
):
    from unittest.mock import AsyncMock

    from lnbits.core.services import blockexplorer
    from lnbits.utils.electrum import ElectrumClient

    _, _, headers = onchain_wallet
    monkeypatch.setattr(settings, "lnbits_blockexplorer_enabled", True)
    monkeypatch.setattr(settings, "lnbits_blockexplorer_network", "test4")
    client = AsyncMock(spec=ElectrumClient)
    client.estimate_fee.return_value = 0.00002
    client.get_transaction.return_value = "deadbeef"
    client.broadcast.return_value = "a" * 64
    monkeypatch.setattr(blockexplorer, "_client", lambda: client)
    fees = await http_client.get("/api/v1/onchain/fees", headers=headers)
    assert fees.status_code == 200, fees.text
    assert fees.json()["fastestFee"] == 2
    raw = await http_client.get(
        "/api/v1/onchain/tx/" + "a" * 64 + "/hex", headers=headers
    )
    assert raw.status_code == 200 and raw.json() == "deadbeef"
    rejected = await http_client.post(
        "/api/v1/onchain/tx",
        headers=headers,
        json={"tx_hex": "deadbeef", "network": "Mainnet"},
    )
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == (
        "Bitcoin network does not match this LNbits wallet"
    )
    client.broadcast.assert_not_awaited()
    broadcast = await http_client.post(
        "/api/v1/onchain/tx",
        headers=headers,
        json={"tx_hex": "deadbeef", "network": "Testnet4"},
    )
    assert broadcast.status_code == 200, broadcast.text
    assert broadcast.json() == "a" * 64
    client.broadcast.assert_awaited_once_with("deadbeef")


@pytest.mark.anyio
async def test_unconfigured_onchain_wallet_is_not_scanned(onchain_wallet, monkeypatch):
    from unittest.mock import AsyncMock

    wallet, _, _ = onchain_wallet
    scan = AsyncMock()
    monkeypatch.setattr(onchain, "_scan", scan)
    await onchain.scan_wallet(wallet.id)
    scan.assert_not_awaited()
    state = await onchain.get_wallet_state(wallet.id)
    assert not state["scanning"] and state["checked_at"] == 0
    assert state["error"] is None and state["snapshots"] == []


@pytest.mark.anyio
async def test_onchain_metadata_and_seed_survive_generic_wallet_updates(
    http_client, onchain_wallet
):
    from lnbits.core.crud.wallets import (
        get_wallet_for_key,
        get_wallets_ids,
        get_wallets_paginated,
        update_wallet,
    )

    wallet, user, headers = onchain_wallet
    response = await http_client.post(
        "/api/v1/onchain/hot-wallet",
        headers={**headers, "X-Onchain-Recovery-Phrase": PHRASE},
        json={"title": "Onchain savings", "network": "Testnet4"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["id"] == wallet.id
    assert "encrypted_seed" not in response.text
    query = """SELECT onchain_encrypted_seed, onchain_meta, onchain_config,
        onchain_network FROM wallets WHERE id = :id"""
    stored = dict(await db.fetchone(query, {"id": wallet.id}))
    assert stored["onchain_encrypted_seed"]
    meta = json.loads(stored["onchain_meta"])
    assert meta["masterpub"] == response.json()["onchain_meta"]["masterpub"]
    assert meta["fingerprint"] == response.json()["onchain_meta"]["fingerprint"]
    assert meta["script_type"] == "p2wpkh"
    assert meta["accountPath"] == "m/84'/1'/0'"
    assert "network" not in json.loads(stored["onchain_config"])
    loaded = await get_wallet(wallet.id)
    assert loaded and loaded.name == "Onchain savings"
    assert "onchain_encrypted_seed" not in loaded.model_dump()
    assert await get_wallet_for_key(wallet.adminkey)
    assert await get_wallets(user.id)
    assert wallet.id in await get_wallets_ids(user.id)
    assert (await get_wallets_paginated(user.id)).data
    loaded.name = "Renamed onchain wallet"
    await update_wallet(loaded)
    assert dict(await db.fetchone(query, {"id": wallet.id})) == stored
    accounts = await http_client.get("/api/v1/wallet/onchain", headers=headers)
    assert accounts.status_code == 200
    assert accounts.json()["name"] == "Renamed onchain wallet"
    backup = await http_client.post(
        f"/api/v1/onchain/hot-wallet/{wallet.id}/backup", headers=headers
    )
    assert backup.json()["mnemonic"] == PHRASE
    removed = await http_client.delete(
        f"/api/v1/wallet/onchain/{wallet.id}", headers=headers
    )
    assert removed.status_code == 409
    assert dict(await db.fetchone(query, {"id": wallet.id})) == stored


@pytest.mark.anyio
async def test_onchain_scan_metadata_preserves_setup_and_newer_leases(
    http_client, onchain_wallet
):
    wallet, _, headers = onchain_wallet
    account = await add_watch(http_client, headers)
    original = await db.fetchone(
        "SELECT onchain_meta FROM wallets WHERE id = :id", {"id": wallet.id}
    )
    meta = json.loads(original["onchain_meta"])
    assert meta["accountPath"] == "m/84'/1'/0'"
    assert meta["xpub"] in meta["masterpub"]
    assert meta == account["onchain_meta"]
    meta["sync_checked_at"] = 42
    checkpoint = ScanCheckpoint(height=100, block_hash="b" * 64)
    # Simulate metadata written after scan acquisition but before completion.
    meta["accountPath"] = "m/84'/1'/0'"
    await db.execute(
        """UPDATE wallets SET onchain_sync_lease_until = 100,
        onchain_meta = :meta WHERE id = :id""",
        {"id": wallet.id, "meta": json.dumps(meta)},
    )
    assert not await onchain._finish_scan(wallet.id, 99, None, checkpoint=checkpoint)
    row = await db.fetchone(
        "SELECT onchain_meta, onchain_sync_lease_until FROM wallets WHERE id = :id",
        {"id": wallet.id},
    )
    assert row["onchain_sync_lease_until"] == 100
    assert json.loads(row["onchain_meta"]) == meta
    assert await onchain._finish_scan(
        wallet.id, 100, "Explorer unavailable", checkpoint=checkpoint
    )
    state = await onchain.get_wallet_state(wallet.id)
    assert state["checked_at"] == 42
    assert state["error"] == "Explorer unavailable"
    assert not state["scanning"]
    assert not state["sync_due"]
    failed_wallet = await get_onchain_wallet(wallet.id)
    assert failed_wallet and failed_wallet.onchain_meta.sync_failed_at > 0
    assert failed_wallet.onchain_meta.sync_checkpoint is None
    await db.execute(
        "UPDATE wallets SET onchain_sync_lease_until = 101 WHERE id = :id",
        {"id": wallet.id},
    )
    assert await onchain._finish_scan(wallet.id, 101, None, checkpoint=checkpoint)
    row = await db.fetchone(
        "SELECT onchain_meta FROM wallets WHERE id = :id", {"id": wallet.id}
    )
    updated = json.loads(row["onchain_meta"])
    assert updated["sync_error"] is None
    assert updated["sync_checked_at"] > 42
    assert updated["sync_failed_at"] == 0
    assert updated["sync_checkpoint"] == checkpoint.model_dump()
    for key in ("masterpub", "fingerprint", "script_type", "accountPath"):
        assert updated[key] == meta[key]


@pytest.mark.anyio
@pytest.mark.parametrize("error", [None, "Explorer unavailable"])
async def test_finish_scan_preserves_newer_lease_between_read_and_write(
    http_client, onchain_wallet, monkeypatch, error
):
    wallet, _, headers = onchain_wallet
    account = await add_watch(http_client, headers)
    meta = account["onchain_meta"]
    meta["sync_checked_at"] = 42
    await db.execute(
        "UPDATE wallets SET onchain_meta = :meta, onchain_sync_lease_until = 100 "
        "WHERE id = :id",
        {"id": wallet.id, "meta": json.dumps(meta)},
    )
    execute = db.execute
    changed = False

    async def concurrent_update(query, values=None):
        nonlocal changed
        if not changed and query.startswith(
            "UPDATE wallets SET onchain_sync_lease_until = 0"
        ):
            changed = True
            meta["custom_metadata"] = {"note": "written while finishing the scan"}
            await execute(
                "UPDATE wallets SET onchain_meta = :meta, "
                "onchain_sync_lease_until = :lease WHERE id = :id",
                {
                    "id": wallet.id,
                    "meta": json.dumps(meta),
                    "lease": 101,
                },
            )
        return await execute(query, values)

    monkeypatch.setattr(db, "execute", concurrent_update)
    assert not await onchain._finish_scan(wallet.id, 100, error)
    assert changed
    row = await db.fetchone(
        "SELECT onchain_meta, onchain_sync_lease_until FROM wallets WHERE id = :id",
        {"id": wallet.id},
    )
    updated = json.loads(row["onchain_meta"])
    assert row["onchain_sync_lease_until"] == 101
    assert updated == meta


@pytest.mark.anyio
async def test_watch_removal_clears_onchain_state_and_allows_fresh_setup(
    http_client, onchain_wallet
):
    from lnbits.core.models.wallets import OnchainConfig

    wallet, _, headers = onchain_wallet
    stored_wallet = await get_onchain_wallet(wallet.id)
    assert stored_wallet
    config = stored_wallet.onchain_config
    config.sats_denominated = False
    config.receive_gap_limit = 2
    await update_onchain_wallet_config(config, wallet.id)
    account = await add_watch(http_client, headers)
    assert account["id"] == wallet.id
    assert not {"adminkey", "inkey", "onchain_encrypted_seed"} & account.keys()
    assert len(await get_addresses(wallet.id)) == 2 + config.change_gap_limit
    removed = await http_client.delete(
        f"/api/v1/wallet/onchain/{wallet.id}", headers=headers
    )
    assert removed.status_code < 300
    assert await get_wallet(wallet.id)
    assert await get_addresses(wallet.id) == []
    stored_wallet = await get_onchain_wallet(wallet.id)
    assert stored_wallet
    assert stored_wallet.onchain_config == OnchainConfig()
    assert (
        await http_client.get("/api/v1/wallet/onchain", headers=headers)
    ).json() is None
    state = await onchain.get_wallet_state(wallet.id)
    assert state["snapshots"] == [] and state["balance_sat"] == 0
    assert not state["scanning"] and state["error"] is None
    config = stored_wallet.onchain_config
    await update_onchain_wallet_config(config, wallet.id, network="Testnet4")
    assert (await add_watch(http_client, headers))["id"] == wallet.id


@pytest.mark.anyio
async def test_onchain_setup_does_not_prevent_permanent_deletion(
    http_client, onchain_wallet, monkeypatch
):
    from lnbits.core.crud.wallets import force_delete_wallet

    wallet, _, headers = onchain_wallet
    execute = db.execute

    async def setup_before_delete(query, values=None):
        if query.lstrip().startswith("DELETE FROM wallets"):
            created = await http_client.post(
                "/api/v1/onchain/hot-wallet",
                headers={**headers, "X-Onchain-Recovery-Phrase": PHRASE},
                json={"title": "Recovery race", "network": "Testnet4"},
            )
            assert created.status_code == 200, created.text
        return await execute(query, values)

    monkeypatch.setattr(db, "execute", setup_before_delete)
    await force_delete_wallet(wallet.id)
    assert await get_wallet(wallet.id, deleted=None) is None
    backup = await http_client.post(
        f"/api/v1/onchain/hot-wallet/{wallet.id}/backup", headers=headers
    )
    assert backup.status_code == 404


@pytest.mark.anyio
async def test_inflight_snapshot_cannot_recreate_removed_addresses(
    http_client, onchain_wallet
):
    from unittest.mock import AsyncMock

    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    address = (await get_addresses(wallet.id))[0]
    tx, coin = chain_fixture(address.address)
    started, finish = asyncio.Event(), asyncio.Event()

    async def history(_address, **_kwargs):
        started.set()
        await finish.wait()
        return [tx]

    client = cast(
        MempoolExplorer,
        SimpleNamespace(history=history, utxos=AsyncMock(return_value=[coin])),
    )
    task = asyncio.create_task(onchain.scan_address(client, address))
    try:
        await asyncio.wait_for(started.wait(), 2)
        removed = await http_client.delete(
            f"/api/v1/wallet/onchain/{wallet.id}", headers=headers
        )
        assert removed.status_code < 300
    finally:
        finish.set()
        await task
    state = await onchain.get_wallet_state(wallet.id)
    assert state["addresses"] == state["snapshots"] == []
    assert state["balance_sat"] == 0


@pytest.mark.anyio
async def test_scan_cannot_follow_reconfigured_wallet_onto_another_network(
    http_client, onchain_wallet, monkeypatch
):
    wallet, _, headers = onchain_wallet
    await add_watch(http_client, headers)
    old_addresses = {address.address for address in await get_addresses(wallet.id)}
    started, finish = asyncio.Event(), asyncio.Event()
    scanned = set()

    async def explorer(request):
        if request.url.path.endswith("/blocks/tip/height"):
            return httpx.Response(200, text="100")
        if "/block-height/" in request.url.path:
            return httpx.Response(200, text="b" * 64)
        scanned.add(request.url.path.split("/")[-2])
        started.set()
        await finish.wait()
        return httpx.Response(200, json=[])

    monkeypatch.setattr(
        onchain,
        "explorer_client",
        lambda config, network: MempoolExplorer(
            config,
            network,
            httpx.AsyncClient(
                base_url=mempool_url(config, network) + "/",
                transport=httpx.MockTransport(explorer),
            ),
        ),
    )
    task = asyncio.create_task(onchain._scan(wallet.id))
    try:
        await asyncio.wait_for(started.wait(), 2)
        removed = await http_client.delete(
            f"/api/v1/wallet/onchain/{wallet.id}", headers=headers
        )
        assert removed.status_code < 300
        descriptor, _ = wallet_descriptor(PHRASE, "Mainnet")
        replaced = await http_client.post(
            "/api/v1/wallet/onchain",
            headers=headers,
            json={"masterpub": descriptor, "title": "Mainnet", "network": "Mainnet"},
        )
        assert replaced.status_code == 200, replaced.text
    finally:
        finish.set()
        await task
    assert task.result() == "Wallet was removed or reconfigured during the scan."
    assert scanned <= old_addresses
    state = await onchain.get_wallet_state(wallet.id)
    assert state["addresses"] and state["snapshots"] == []
