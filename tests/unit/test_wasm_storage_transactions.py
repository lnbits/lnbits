import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncTransaction
from wasmtime import WasmtimeError, component, wat2wasm

from lnbits.core.models.extensions import ExtensionPermission
from lnbits.core.services import extensions
from lnbits.core.wasm_ext.api.host import ExtensionHostAPI
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.api.runtime import ExtensionAPIHost
from lnbits.core.wasm_ext.routes.api import WasmRoutePayload, _wasm_route_context
from lnbits.core.wasm_ext.storage import crud, transactions
from lnbits.core.wasm_ext.storage.transactions import owner_lock
from lnbits.core.wasm_ext.wasm import invoke
from lnbits.core.wasm_ext.wasm.config import WasmAPIRouteConfig, WasmExtensionExport
from lnbits.core.wasm_ext.wasm.loader import WasmExtension
from lnbits.db import DB_TYPE, SQLITE, Database
from lnbits.settings import UpdateSettings
from tests.helpers import make_installable_extension
from tests.unit.test_wasm_extension_permissions import _wasm_config
from tests.unit.test_wasm_extension_storage import _write_storage_extension

TX = "ext.storage.transaction"
READ = "ext.storage.read"
WRITE = "ext.storage.write"
START = "storage.start_transaction"
COMMIT = "storage.commit_transaction"
ROLLBACK = "storage.rollback_transaction"
ROW = {"table": "threads", "id": "item"}
pytestmark = pytest.mark.anyio


@pytest.fixture
async def ext(settings, tmp_path, mocker):
    settings.lnbits_data_folder = str(tmp_path)
    settings.lnbits_wasm_extensions_path = str(tmp_path / "extensions")
    ext_id = "tx_" + uuid4().hex[:8]
    _write_storage_extension(settings, ext_id)
    mocker.patch.object(crud, "_update_wasm_migration_version")
    await crud.migrate_wasm_extension_database(make_installable_extension(ext_id))
    return ext_id


def host(
    ext,
    owner: str | None = "alice",
    permissions=(TX, READ, WRITE),
    context="event",
    **limits,
):
    return ExtensionAPIHost(
        ExtensionHostAPI(
            ext, permissions, context=context, owner_id=owner, runtime_limits=limits
        )
    )


async def put(api, title, tx=None):
    await api.invoke(
        "storage.set",
        {"table": "threads", "data": {"id": "item", "title": title}, **(tx or {})},
    )


async def get(api, tx=None):
    response = await api.invoke("storage.get", {**ROW, **(tx or {})})
    return json.loads(response["dataJson"] or "null")


@pytest.mark.parametrize("finish", [COMMIT, ROLLBACK])
async def test_inventory_and_history(ext, finish):
    api, reader = host(ext), host(ext)
    await put(api, "10")
    for remaining in ["9", "8"]:
        tx = await api.invoke(START)
        assert UUID(tx["txId"]).version == 4
        await put(api, remaining, tx)
        await api.invoke(
            "storage.set",
            {
                "table": "messages",
                "data": {"id": remaining, "thread_id": "item", "message": remaining},
                **tx,
            },
        )
        page = await api.invoke("storage.get_paginated", {"table": "messages", **tx})
        assert remaining in [row["message"] for row in json.loads(page["rowsJson"])]
        assert (await get(api, tx))["title"] == remaining
        assert (await get(reader))["title"] != remaining
        await api.invoke(finish, tx)
        with pytest.raises(ValueError, match="transaction ID"):
            await get(api, tx)
        with pytest.raises(ValueError, match="transaction ID"):
            await api.invoke(COMMIT, tx)

    assert (await get(api))["title"] == ("8" if finish == COMMIT else "10")
    page = await reader.invoke("storage.get_paginated", {"table": "messages"})
    assert page["total"] == (2 if finish == COMMIT else 0)
    tx = await api.invoke(START)
    await api.invoke("storage.delete", {**ROW, **tx})
    assert await get(api, tx) is None
    assert await get(reader)
    await api.invoke(finish, tx)
    assert (await get(reader) is None) == (finish == COMMIT)
    await put(api, "restocked")
    assert (await get(reader))["title"] == "restocked"


@pytest.mark.parametrize("method", ["storage.set", "storage.delete"])
async def test_skipped_history_write_aborts_inventory_change(ext, method):
    api, bob = host(ext), host(ext, "bob")
    await put(api, "10")
    history = {"id": "entry", "thread_id": "item", "message": "original"}
    await bob.invoke("storage.set", {"table": "messages", "data": history})
    request = {"table": "messages", "id": "entry"}
    if method == "storage.set":
        request = {"table": "messages", "data": {**history, "message": "sold"}}

    tx = await api.invoke(START)
    await put(api, "9", tx)
    with pytest.raises(ValueError, match="write affected no rows"):
        await api.invoke(method, {**request, **tx})
    with pytest.raises(ValueError, match="transaction ID"):
        await api.invoke(COMMIT, tx)
    assert (await get(api))["title"] == "10"
    # Legacy calls still ignore a write that does not match the owner.
    assert await api.invoke(method, request) == {"ok": True}
    row = await bob.invoke("storage.get", {"table": "messages", "id": "entry"})
    assert json.loads(row["dataJson"]) == history


async def test_claim_once(ext):
    await put(host(ext), "available")

    async def claim():
        api = host(ext)
        tx = await api.invoke(START)
        item = await get(api, tx)
        if item["title"] == "claimed":
            await api.invoke(ROLLBACK, tx)
            return False
        await asyncio.sleep(0.01)
        await put(api, "claimed", tx)
        await api.invoke(COMMIT, tx)
        return True

    assert sorted(await asyncio.gather(claim(), claim())) == [False, True]


async def test_lock_scope_and_waiting_writers(ext, settings):
    other = ext + "_other"
    _write_storage_extension(settings, other)
    await crud.migrate_wasm_extension_database(make_installable_extension(other))
    api = host(ext, wasm_runtime_transaction_timeout_ms=2000)
    tx = await api.invoke(START)
    for independent in [host(other), host(ext, "bob")]:
        own = await independent.invoke(START)
        await put(independent, "independent", own)
        await independent.invoke(COMMIT, own)
        with pytest.raises(ValueError, match="transaction ID"):
            await get(independent, tx)
    assert await get(api, tx) is None
    short = host(ext, wasm_runtime_transaction_lock_timeout_ms=20)
    with pytest.raises(ValueError, match="lock acquisition"):
        await short.invoke(START)
    with pytest.raises(ValueError, match="lock acquisition"):
        await put(short, "blocked")
    with pytest.raises(ValueError, match="transaction ID"):
        await get(short, tx)
    writer = asyncio.create_task(put(host(ext), "waiting"))
    await asyncio.sleep(0.01)
    assert not writer.done()
    await api.invoke(ROLLBACK, tx)
    await asyncio.wait_for(writer, 1)
    # The table-wide id already belongs to Bob.
    assert await get(api) is None
    assert (await get(host(ext, "bob")))["title"] == "independent"


@pytest.mark.parametrize(
    "error", ["missing", "invalid", "nested", "table", "data", "sql"]
)
async def test_failed_operation_aborts_prior_writes(ext, error):
    api = host(ext)
    tx = await api.invoke(START)
    await put(api, "uncommitted", tx)
    with pytest.raises(ValueError):
        if error == "nested":
            await api.invoke(START)
        elif error == "table":
            await api.invoke("storage.get", {**ROW, **tx, "table": "unknown"})
        elif error == "data":
            await api.invoke("storage.set", {"table": "threads", "dataJson": "{", **tx})
        elif error == "sql":
            await api.invoke(
                "storage.set",
                {"table": "threads", "data": {"id": "missing-title"}, **tx},
            )
        else:
            await get(api, {} if error == "missing" else {"txId": "invalid"})
    assert api.api.storage.active is None
    assert await get(api) is None
    with pytest.raises(ValueError, match="transaction ID"):
        await api.invoke(COMMIT, tx)


@pytest.mark.parametrize("context", ["event", "schedule", "websocket", "admin"])
async def test_authorized_owner_contexts(ext, context):
    api = host(ext, context=context)
    await api.invoke(ROLLBACK, await api.invoke(START))


async def test_permissions(ext):
    extension = make_installable_extension(ext)
    config = _wasm_config(ext, [{"id": TX}])
    grant = [ExtensionPermission(id=TX)]
    with pytest.raises(ValueError, match="approval"):
        validate_wasm_extension_permissions(extension, None, config)
    assert validate_wasm_extension_permissions(extension, grant, config) == grant
    assert validate_wasm_extension_permissions(extension, [], config) == []
    for denied in [
        host(ext, permissions=[READ, WRITE]),
        host(ext, context="websocket-handshake"),
        host(ext, owner=None, context="user"),
        host(ext, owner=None),
    ]:
        with pytest.raises(PermissionError):
            await denied.invoke(START)
    api = host(ext, permissions=[TX])
    with pytest.raises(PermissionError, match=READ):
        await get(api, await api.invoke(START))
    with pytest.raises(PermissionError, match=WRITE):
        await put(api, "unauthorized", await api.invoke(START))
    assert api.api.storage.active is None


async def test_public_owner_context(ext, mocker):
    await put(host(ext), "source")
    route = WasmAPIRouteConfig.model_validate(
        {
            "method": "POST",
            "path": "/claim",
            "export": "claim",
            "auth": "public",
            "ownerContext": {"table": "threads", "idParam": "source"},
        }
    )
    for source in ["invalid", "item"]:
        payload = WasmRoutePayload({"source": source}, request_bytes=10)
        extension = mocker.Mock(spec=WasmExtension, id=ext)
        if source == "invalid":
            with pytest.raises(PermissionError):
                await _wasm_route_context(extension, route, payload)
            continue
        context, owner = await _wasm_route_context(extension, route, payload)
        api = host(ext, owner, context=context)
        tx = await api.invoke(START)
        assert (await get(api, tx))["title"] == "source"
        await api.invoke(COMMIT, tx)


async def test_public_storage_policies(ext):
    permissions = [
        TX,
        WRITE,
        {
            "id": "ext.storage.read_public",
            "policies": [
                {
                    "table_name": "messages",
                    "public_fields": ["message", "thread_id"],
                    "source_id_field": "thread_id",
                }
            ],
        },
        {
            "id": "ext.storage.append_public",
            "policies": [
                {
                    "table": "messages",
                    "source_table": "threads",
                    "source_id_field": "thread_id",
                    "allowed_fields": ["message"],
                    "max_rows_per_source": 1,
                }
            ],
        },
    ]
    api = host(ext, permissions=permissions)
    tx = await api.invoke(START)
    await put(api, "private", tx)
    message = {"table": "messages", "sourceId": "item", "data": {"message": "public"}}
    created = await api.invoke("storage.append_public", {**message, **tx})
    response = await api.invoke(
        "storage.get_public", {"table": "messages", **created, **tx}
    )
    assert json.loads(response["dataJson"]) == {
        "thread_id": "item",
        "message": "public",
    }
    page = await api.invoke("storage.get_public_paginated", {**message, **tx})
    assert page["total"] == 1
    await api.invoke(COMMIT, tx)
    with pytest.raises(PermissionError, match="limit"):
        await api.invoke(
            "storage.append_public", {**message, **await api.invoke(START)}
        )
    bob = host(ext, "bob", permissions)
    with pytest.raises(PermissionError, match="owner"):
        await bob.invoke(
            "storage.append_public", {**message, **await bob.invoke(START)}
        )
    with pytest.raises(PermissionError, match="publicly readable"):
        await api.invoke("storage.get_public", {**ROW, **await api.invoke(START)})


async def test_ordinary_write_waits_for_commit(ext):
    api = host(ext)
    tx = await api.invoke(START)
    await put(api, "first", tx)
    writer = asyncio.create_task(put(host(ext), "second"))
    await asyncio.sleep(0.02)
    assert not writer.done()
    await api.invoke(COMMIT, tx)
    await asyncio.wait_for(writer, 1)
    assert (await get(api))["title"] == "second"


@pytest.fixture
def slow_storage_close(mocker):
    closing, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def delayed_close(db):
        async with crud.storage_connection(db) as conn:
            yield conn
            closing.set()
            await release.wait()

    mocker.patch.object(transactions, "storage_connection", delayed_close)
    return closing, release


@pytest.mark.parametrize(
    "method", ["storage.set", "storage.delete", "storage.append_public"]
)
async def test_confirmed_ordinary_write_survives_slow_cleanup(
    ext, slow_storage_close, method
):
    closing, release = slow_storage_close
    await crud.storage_set_row(
        ext, "threads", {"id": "item", "title": "original"}, "alice"
    )
    permissions = [WRITE]
    request = ROW
    if method == "storage.set":
        request = {"table": "threads", "data": {"id": "item", "title": "saved"}}
    elif method == "storage.append_public":
        permissions = [
            {
                "id": "ext.storage.append_public",
                "policies": [
                    {
                        "table": "messages",
                        "source_table": "threads",
                        "source_id_field": "thread_id",
                        "allowed_fields": ["message"],
                    }
                ],
            }
        ]
        request = {
            "table": "messages",
            "sourceId": "item",
            "data": {"message": "saved"},
        }
    api = host(ext, permissions=permissions, wasm_runtime_max_execution_ms=300)
    write = asyncio.create_task(api.invoke(method, request))
    lock = owner_lock(ext, "alice")
    try:
        await asyncio.wait_for(closing.wait(), 2)
        result = await asyncio.wait_for(write, 2)
        assert lock.locked()
        reader = host(ext)
        if method == "storage.append_public":
            page = await reader.invoke("storage.get_paginated", {"table": "messages"})
            assert page["total"] == 1
            assert json.loads(page["rowsJson"])[0]["id"] == result["id"]
        elif method == "storage.delete":
            assert await get(reader) is None
        else:
            assert (await get(reader))["title"] == "saved"
        with pytest.raises(ValueError, match="lock acquisition"):
            await put(host(ext, wasm_runtime_transaction_lock_timeout_ms=20), "blocked")
    finally:
        release.set()
    await asyncio.wait_for(put(host(ext), "next"), 2)
    async with asyncio.timeout(2), lock:
        assert (await get(host(ext)))["title"] == "next"


@pytest.mark.parametrize("action", ["cancel_before", "cancel_after", "timeout"])
async def test_ordinary_write_interrupted_at_commit(ext, mocker, action):
    api = host(
        ext,
        permissions=[WRITE],
        wasm_runtime_max_execution_ms=300 if action == "timeout" else 0,
    )
    entered, release = asyncio.Event(), asyncio.Event()
    real_commit = AsyncConnection.commit
    submissions = 0

    async def delayed_commit(connection):
        nonlocal submissions
        # Skip the schema initialization commit.
        conn = api.api.storage.conn
        if conn is None or conn.conn is not connection:
            return await real_commit(connection)
        if action == "cancel_before":
            entered.set()
            await release.wait()
        submissions += 1
        await real_commit(connection)
        entered.set()
        await release.wait()

    mocker.patch.object(AsyncConnection, "commit", delayed_commit)
    write = asyncio.create_task(put(api, "saved"))
    lock = owner_lock(ext, "alice")
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if action == "timeout":
            with pytest.raises(ValueError, match="commit outcome is unknown"):
                await asyncio.wait_for(write, 2)
        else:
            write.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(write, 2)
        assert lock.locked() == (action != "cancel_before")
    finally:
        release.set()
    async with asyncio.timeout(2), lock:
        assert submissions == (0 if action == "cancel_before" else 1)
        assert bool(await get(host(ext))) == (action != "cancel_before")


@pytest.mark.parametrize(
    ("cause", "stall"),
    [
        ("timeout", "rollback"),
        ("cancel", "dispose"),
        ("stop", "rollback"),
        ("error", "dispose"),
    ],
)
async def test_bounded_cleanup_during_start(ext, mocker, cause, stall):
    preparing, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    api = host(
        ext, wasm_runtime_transaction_timeout_ms=300 if cause == "timeout" else 2000
    )
    lock = owner_lock(ext, "alice")
    target, method = (
        (AsyncTransaction, "close") if stall == "rollback" else (AsyncEngine, "dispose")
    )
    original = getattr(target, method)

    async def prepare(conn, deadline):
        preparing.set()
        if cause == "error":
            raise ValueError("initialization failed")
        await asyncio.Event().wait()

    async def delayed_close(resource):
        closing.set()
        await release.wait()
        await original(resource)

    mocker.patch.object(transactions, "_CLEANUP_WAIT_SECONDS", 0.05)
    prepare_call = mocker.patch.object(
        transactions, "prepare_transaction_operation", side_effect=prepare
    )
    cleanup = mocker.patch.object(
        target, method, autospec=True, side_effect=delayed_close
    )
    start = asyncio.create_task(api.invoke(START))
    try:
        await asyncio.wait_for(preparing.wait(), 2)
        assert api.api.storage.active is None
        if cause == "cancel":
            start.cancel()
        elif cause == "stop":
            await asyncio.wait_for(api.api.storage.close(), 1)
        await asyncio.wait_for(closing.wait(), 2)
        done, _ = await asyncio.wait({start}, timeout=0.5)
        assert start in done
        if cause == "cancel":
            assert start.cancelled()
        else:
            message = "initialization failed" if cause == "error" else "timed out"
            with pytest.raises(ValueError, match=message):
                start.result()
        assert lock.locked()
        with pytest.raises(ValueError, match="lock acquisition"):
            await put(host(ext, wasm_runtime_transaction_lock_timeout_ms=20), "blocked")
    finally:
        release.set()
    async with asyncio.timeout(2), lock:
        assert prepare_call.await_args.args[0].conn.sync_connection.closed
        assert cleanup.await_count == 1
    mocker.stop(prepare_call)
    api = host(ext)
    await api.invoke(ROLLBACK, await api.invoke(START))


async def test_cancel_during_failed_connection_disposal(ext, mocker):
    closing, release = asyncio.Event(), asyncio.Event()
    dispose = AsyncEngine.dispose

    async def delayed_dispose(engine):
        closing.set()
        await release.wait()
        await dispose(engine)

    mocker.patch.object(transactions, "_CLEANUP_WAIT_SECONDS", 0.05)
    mocker.patch.object(Database, "connect", side_effect=SQLAlchemyError())
    cleanup = mocker.patch.object(
        AsyncEngine, "dispose", autospec=True, side_effect=delayed_dispose
    )
    lock = owner_lock(ext, "alice")
    start = asyncio.create_task(host(ext).invoke(START))
    try:
        await asyncio.wait_for(closing.wait(), 2)
        start.cancel()
        done, _ = await asyncio.wait({start}, timeout=0.5)
        assert start in done and start.cancelled()
        assert lock.locked()
    finally:
        release.set()
    async with asyncio.timeout(2), lock:
        assert cleanup.await_count == 1


async def test_dispatch_during_transaction(ext):
    api = host(ext, permissions=(TX, READ, WRITE, "utils.basic"))
    for method in [
        "wallet.list_user_wallets",
        "http.request",
        "onchain.payment_status",
        "websocket.send",
        "nostr.publish_event",
        "messaging.send_email",
        "messaging.send_nostr_dm",
        "messaging.send_telegram_message",
        "notifications.send_user_notification",
        "extension.api.request",
        "scheduler.list",
        "utils.currencies.rate",
        "utils.lnurl.resolve",
    ]:
        await api.invoke(START)
        await api.invoke("system.now")
        await api.invoke("system.settings")
        await api.invoke("utils.fee_reserve", {"amountMsat": 1000})
        await api.invoke("system.random_id", {"prefix": "test"})
        await api.invoke("system.log", {"level": "info", "message": "test"})
        await api.invoke("nostr.generate_keypair")
        with pytest.raises(PermissionError, match="prohibited"):
            await api.invoke(method)
        assert api.api.storage.active is None


@pytest.mark.parametrize("limit", ["transaction", "execution"])
async def test_idle_deadline_without_calls(ext, limit):
    options = {"wasm_runtime_transaction_timeout_ms": 150}
    if limit == "execution":
        options = {
            "wasm_runtime_max_execution_ms": 150,
            "wasm_runtime_transaction_timeout_ms": 3000,
        }
    api = host(ext, context="event", owner="alice", **options)
    tx = await api.invoke(START)
    await put(api, "lost", tx)
    active = api.api.storage.active
    assert active
    await asyncio.wait_for(active.watchdog, 1)
    assert not active.lock.locked()
    assert active.conn.conn.sync_connection.closed
    assert not active.transaction.is_active
    assert await get(host(ext)) is None
    with pytest.raises(ValueError):
        await api.invoke(COMMIT, tx)


async def test_database_lock_wait_obeys_deadline(ext):
    db = Database(f"ext_{ext}")
    await put(host(ext), "original")
    async with db.connect() as blocker:
        async with blocker.conn.begin():
            await blocker.conn.exec_driver_sql(
                f"UPDATE {ext}.threads SET title = 'held' WHERE id = 'item'"  # noqa: S608
            )
            api = host(ext, wasm_runtime_transaction_timeout_ms=150)
            tx = await api.invoke(START)
            started = time.monotonic()
            with pytest.raises(ValueError):
                await asyncio.wait_for(put(api, "too late", tx), 1)
            assert time.monotonic() - started < 1
            assert api.api.storage.active is None
    await db.engine.dispose()
    assert (await get(host(ext)))["title"] == "held"


async def test_cancellation_drains_pending_operation_before_unlock(ext, mocker):
    api = host(ext, wasm_runtime_transaction_timeout_ms=2000)
    tx = await api.invoke(START)
    await put(api, "uncommitted", tx)
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def pending_read(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
            await release.wait()

    mocker.patch(
        "lnbits.core.wasm_ext.api.host.storage_get_row", side_effect=pending_read
    )
    query = asyncio.create_task(get(api, tx))
    await asyncio.wait_for(started.wait(), 1)
    closing = asyncio.create_task(api.api.storage.close())
    try:
        await asyncio.wait_for(cancelled.wait(), 1)
        assert owner_lock(ext, "alice").locked()
        assert not closing.done()
    finally:
        release.set()
        await closing
    with pytest.raises(ValueError):
        await query
    assert not owner_lock(ext, "alice").locked()
    assert await crud.storage_get_row(ext, "threads", "item", "alice") is None


async def test_expiry_during_commit(ext, mocker):
    api = host(ext, wasm_runtime_transaction_timeout_ms=150)
    tx = await api.invoke(START)
    await put(api, "slow", tx)
    entered = asyncio.Event()
    real_commit = AsyncTransaction.commit

    async def slow_commit(transaction):
        entered.set()
        await asyncio.sleep(1)
        await real_commit(transaction)

    mocker.patch.object(AsyncTransaction, "commit", slow_commit)
    with pytest.raises(ValueError, match="timed out"):
        await api.invoke(COMMIT, tx)
    assert entered.is_set()
    assert not owner_lock(ext, "alice").locked()
    assert await get(host(ext)) is None


@pytest.mark.skipif(DB_TYPE != SQLITE, reason="Requires SQLite's worker thread")
@pytest.mark.parametrize("confirmed", [True, False])
async def test_deadline_after_sqlite_commit_submission(ext, mocker, confirmed):
    if not confirmed:
        mocker.patch.object(transactions, "_COMMIT_CONFIRMATION_SECONDS", 0.1)
    api = host(ext)
    tx = await api.invoke(START)
    await put(api, "committed", tx)
    active = api.api.storage.active
    assert active
    raw = await active.conn.conn.get_raw_connection()
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def pause_commit(statement):
        if statement == "COMMIT":
            loop.call_soon_threadsafe(entered.set)
            release.wait(5)

    await raw.driver_connection.set_trace_callback(pause_commit)
    commit = asyncio.create_task(api.invoke(COMMIT, tx))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if confirmed:
            await asyncio.sleep(max(0, active.deadline - time.monotonic()) + 0.02)
            assert not commit.done()
        else:
            with pytest.raises(ValueError, match="commit outcome is unknown"):
                await asyncio.wait_for(commit, 2)
            assert not active.conn.conn.sync_connection.closed
        assert active.lock.locked()
    finally:
        release.set()
    if confirmed:
        assert await asyncio.wait_for(commit, 2) == {"ok": True}
    async with asyncio.timeout(2), active.lock:
        assert active.conn.conn.sync_connection.closed
    assert (await get(host(ext)))["title"] == "committed"


@pytest.fixture
def pending_commit(mocker):
    committed, release = asyncio.Event(), asyncio.Event()
    real_commit = AsyncTransaction.commit

    async def delayed_ack(transaction):
        await real_commit(transaction)
        committed.set()
        await release.wait()

    calls = mocker.patch.object(
        AsyncTransaction, "commit", autospec=True, side_effect=delayed_ack
    )
    return committed, release, calls


@pytest.mark.parametrize("cancel", [True, False])
async def test_unconfirmed_commit_retains_resources(ext, pending_commit, cancel):
    committed, release, calls = pending_commit
    api = host(ext)
    tx = await api.invoke(START)
    await put(api, "committed", tx)
    active = api.api.storage.active
    assert active
    commit = asyncio.create_task(api.invoke(COMMIT, tx))
    try:
        await asyncio.wait_for(committed.wait(), 2)
        if cancel:
            commit.cancel()
        done, _ = await asyncio.wait({commit}, timeout=2)
        assert commit in done
        if cancel:
            assert commit.cancelled()
        else:
            with pytest.raises(ValueError, match="commit outcome is unknown"):
                commit.result()
        assert api.api.storage.active is None
        await asyncio.wait_for(api.api.storage.close(), 1)
        assert active.lock.locked()
        assert not active.conn.conn.sync_connection.closed
        assert active.commit_task and not active.commit_task.done()
        other = host(ext, wasm_runtime_transaction_lock_timeout_ms=20)
        with pytest.raises(ValueError, match="lock acquisition"):
            await put(other, "blocked")
        with pytest.raises(ValueError, match="lock acquisition"):
            await other.invoke(START)
    finally:
        release.set()
    async with asyncio.timeout(2), active.lock:
        assert active.conn.conn.sync_connection.closed
        assert active.commit_task.done() and not active.commit_task.cancelled()
    assert calls.await_count == 1
    assert (await get(host(ext)))["title"] == "committed"
    await put(host(ext), "after cleanup")


async def test_stalled_rollback_does_not_report_success(ext, mocker):
    release = asyncio.Event()
    real_close = AsyncTransaction.close

    async def delayed_close(transaction):
        await release.wait()
        await real_close(transaction)

    mocker.patch.object(transactions, "_CLEANUP_WAIT_SECONDS", 0.1)
    mocker.patch.object(AsyncTransaction, "close", delayed_close)
    api = host(ext)
    tx = await api.invoke(START)
    await put(api, "discard", tx)
    lock = owner_lock(ext, "alice")
    try:
        with pytest.raises(ValueError, match="rollback could not be confirmed"):
            await asyncio.wait_for(api.invoke(ROLLBACK, tx), 1)
        assert lock.locked()
    finally:
        release.set()
    async with asyncio.timeout(2), lock:
        assert await get(host(ext)) is None


async def test_unknown_commit_outcome(ext, mocker):
    api = host(ext)
    tx = await api.invoke(START)
    await put(api, "committed", tx)
    real_commit = AsyncTransaction.commit

    async def lost_ack(transaction):
        await real_commit(transaction)
        raise SQLAlchemyError("lost confirmation")

    mocker.patch.object(AsyncTransaction, "commit", lost_ack)
    with pytest.raises(ValueError, match="commit outcome is unknown"):
        await api.invoke(COMMIT, tx)
    assert api.api.storage.active is None
    assert not owner_lock(ext, "alice").locked()
    assert (await get(host(ext)))["title"] == "committed"


def test_remaining_milliseconds(mocker):
    mocker.patch.object(crud, "time", monotonic=lambda: 1.0)
    assert crud._remaining_ms(1.0005) == 1
    with pytest.raises(TimeoutError):
        crud._remaining_ms(1.0)


def test_transaction_limits():
    defaults = extensions.wasm_runtime_limit_defaults()
    duration = "wasm_runtime_transaction_timeout_ms"
    lock = "wasm_runtime_transaction_lock_timeout_ms"
    assert defaults[duration] == 500
    assert defaults[lock] == 1000
    ext = make_installable_extension("example")
    ext.wasm_runtime_limits = {duration: 3000, lock: 10}
    assert extensions.resolve_wasm_runtime_limits(ext)[duration] == 3000
    assert extensions.resolve_wasm_runtime_limits(ext)[lock] == 10
    for overrides in [{duration: 0}, {duration: 3001}, {lock: 0}]:
        with pytest.raises(ValueError):
            UpdateSettings.model_validate(overrides)
        with pytest.raises(ValueError):
            extensions.validate_wasm_runtime_limit_overrides(overrides)
        assert (
            extensions.validate_wasm_runtime_limit_overrides(overrides, strict=False)
            == {}
        )


@pytest.fixture
def invocation(ext, mocker):
    export = WasmExtensionExport(name="run", visibility="authenticated", sync=True)
    mocker.patch.object(
        invoke,
        "_get_registered_extension",
        return_value=SimpleNamespace(id=ext, exports=[export]),
    )
    installed = make_installable_extension(ext)
    installed.permissions = [ExtensionPermission(id=p) for p in (TX, READ, WRITE)]
    mocker.patch.object(invoke, "_active_installed_extension", return_value=installed)
    mocker.patch.object(extensions, "ensure_wasm_invocation_monitoring_ready")
    mocker.patch.object(extensions, "create_wasm_invocation")
    mocker.patch.object(extensions, "get_wasm_invocation", return_value=None)
    update = mocker.patch.object(extensions, "update_wasm_invocation")

    async def run():
        return await invoke.invoke_wasm_extension_export(
            ext, "run", context="event", owner_id="alice"
        )

    return run, installed, update


@pytest.mark.parametrize("action", ["commit", "rollback", "return", "trap", "legacy"])
async def test_compiled_storage_imports(ext, invocation, mocker, action):
    run, installed, update = invocation
    # Exercise the guest's exit path even when a loaded runner pauses Wasmtime.
    installed.wasm_runtime_limits = {"wasm_runtime_transaction_timeout_ms": 3000}
    if action == "legacy":
        installed.permissions = [ExtensionPermission(id=WRITE)]
    wasm = _storage_component(action)
    mocker.patch.object(
        invoke,
        "_wasm_component",
        side_effect=lambda _, engine: component.Component(engine, wasm),
    )
    if action == "trap":
        with pytest.raises(WasmtimeError, match="unreachable"):
            await run()
    else:
        assert await run() == {}
    saved = await get(host(ext))
    assert bool(saved) == (action in {"commit", "legacy"})
    count = 1 if action == "legacy" else 3 if action in {"commit", "rollback"} else 2
    record = update.await_args.args[0]
    assert record.host_call_count == record.storage_call_count == count
    assert not owner_lock(ext, "alice").locked()
    assert not owner_lock(ext, "alice", sync_export=True).locked()


async def test_legacy_guest_slow_write_cleanup(
    ext, invocation, mocker, slow_storage_close
):
    run, installed, update = invocation
    closing, release = slow_storage_close
    installed.permissions = [ExtensionPermission(id=WRITE)]
    installed.wasm_runtime_limits = {"wasm_runtime_max_execution_ms": 500}
    wasm = _storage_component("legacy")
    mocker.patch.object(
        invoke,
        "_wasm_component",
        side_effect=lambda _, engine: component.Component(engine, wasm),
    )
    task = asyncio.create_task(run())
    lock = owner_lock(ext, "alice")
    try:
        await asyncio.wait_for(closing.wait(), 2)
        assert await asyncio.wait_for(task, 2) == {}
        assert update.await_args.args[0].status == "completed"
        assert lock.locked()
    finally:
        release.set()
    async with asyncio.timeout(2), lock:
        assert await get(host(ext))


@pytest.mark.parametrize("limit", ["host", "storage"])
async def test_exhausted_call_budget_rolls_back(ext, invocation, mocker, limit):
    run, installed, _ = invocation
    installed.wasm_runtime_limits = {f"wasm_runtime_max_{limit}_calls": 2}
    wasm = _storage_component("commit")
    mocker.patch.object(
        invoke,
        "_wasm_component",
        side_effect=lambda _, engine: component.Component(engine, wasm),
    )
    with pytest.raises(ValueError, match="call limit exceeded"):
        await run()
    assert await get(host(ext)) is None
    assert not owner_lock(ext, "alice").locked()


@pytest.mark.parametrize("action", ["timeout", "cancel", "deactivate"])
async def test_invocation_ends_while_commit_pending(
    ext, invocation, mocker, pending_commit, action
):
    run, installed, update = invocation
    committed, release, calls = pending_commit
    # Each stop path must interrupt the wait before the confirmation deadline.
    mocker.patch.object(transactions, "_COMMIT_CONFIRMATION_SECONDS", 10)
    installed.wasm_runtime_limits = {
        "wasm_runtime_transaction_timeout_ms": 3000,
        "wasm_runtime_max_execution_ms": 1000 if action == "timeout" else 0,
    }
    wasm = _storage_component("commit")
    mocker.patch.object(
        invoke,
        "_wasm_component",
        side_effect=lambda _, engine: component.Component(engine, wasm),
    )
    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(committed.wait(), 2)
        if action == "cancel":
            task.cancel()
        elif action == "deactivate":
            mocker.patch.object(extensions, "is_wasm_extension_id", return_value=True)
            mocker.patch.object(type(extensions.settings), "deactivate_extension_paths")
            mocker.patch.object(extensions, "update_installed_extension_state")
            mocker.patch.object(extensions.scheduler, "stop_namespace")
            await asyncio.wait_for(extensions.deactivate_extension(ext), 1)
        done, _ = await asyncio.wait({task}, timeout=2)
        assert task in done
        if action == "cancel":
            assert task.cancelled()
        else:
            with pytest.raises(ValueError, match="commit outcome is unknown"):
                task.result()
        assert update.await_count == 1
        assert not extensions.get_current_wasm_invocations(ext)
        assert not owner_lock(ext, "alice", sync_export=True).locked()
        assert owner_lock(ext, "alice").locked()
    finally:
        release.set()
    async with asyncio.timeout(2), owner_lock(ext, "alice"):
        assert calls.await_count == 1
        assert await get(host(ext))


@pytest.mark.parametrize("action", ["cancel", "deactivate", "stop", "timeout", "idle"])
async def test_stop_during_guest_execution(ext, invocation, mocker, action):
    run, installed, _ = invocation
    if action == "timeout":
        installed.wasm_runtime_limits = {"wasm_runtime_max_execution_ms": 300}
    if action == "idle":
        installed.wasm_runtime_limits = {"wasm_runtime_transaction_timeout_ms": 300}
    entered = asyncio.Event()
    release = threading.Event()

    def guest(_ext, _export, _payload, api, loop, _id, _limits):
        async def write():
            runtime = ExtensionAPIHost(api)
            await put(runtime, "uncommitted", await runtime.invoke(START))
            entered.set()

        asyncio.run_coroutine_threadsafe(write(), loop).result()
        assert release.wait(5)
        return {}

    mocker.patch.object(invoke, "_invoke_wasm_extension_export_sync", side_effect=guest)
    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert owner_lock(ext, "alice").locked()
        if action == "cancel":
            task.cancel()
        elif action == "deactivate":
            assert await extensions.stop_wasm_extension_invocations(ext) == 1
        elif action == "stop":
            mocker.patch.object(extensions, "is_wasm_extension_id", return_value=True)
            mocker.patch.object(extensions.scheduler, "stop_namespace")
            assert await extensions.stop_extension_background_work(ext)
        other = host(ext)
        tx = await asyncio.wait_for(other.invoke(START), 1.5)
        assert await get(other, tx) is None
        await other.invoke(ROLLBACK, tx)
        assert owner_lock(ext, "alice", sync_export=True).locked()
    finally:
        release.set()
        result = await asyncio.gather(task, return_exceptions=True)
    if action == "cancel":
        assert isinstance(result[0], asyncio.CancelledError)
    else:
        assert result == [{}]
    assert not owner_lock(ext, "alice", sync_export=True).locked()


def _storage_component(action):
    # Compile a real component with a legacy two-field set request, or the
    # optional tx-id field and transaction imports. The guest passes the
    # returned UUID (pointer and length at 0 and 4) back to both host calls.
    legacy = action == "legacy"
    finish = "rollback" if action == "rollback" else "commit"
    imports = f"""
        (type $tx-def (record (field "tx-id" string)))
        (export "transaction" (type $tx (eq $tx-def)))
        (export "storage-start-transaction" (func (result $tx)))
        (export "storage-{finish}-transaction" (func (param "tx" $tx) (result $ok)))
    """
    lower = f"""
        (alias export $host "storage-start-transaction" (func $start))
        (alias export $host "storage-{finish}-transaction" (func $finish))
        (core func $start (canon lower (func $start) (memory $mem) (realloc $alloc)))
        (core func $finish (canon lower (func $finish) (memory $mem)))
    """
    functions = """
        (import "host" "start" (func $start (param i32)))
        (import "host" "finish" (func $finish (param i32 i32) (result i32)))
    """
    exports = '(export "start" (func $start)) (export "finish" (func $finish))'
    tx = "i32.const 0 i32.load i32.const 4 i32.load"
    last = {"trap": "unreachable", "return": "", "legacy": ""}.get(
        action, f"{tx} call $finish drop"
    )
    field = '(field "tx-id" (option string))'
    return wat2wasm(f"""(component
        (import "lnbits:extension/host" (instance $host
            (type $ok-def (record (field "ok" bool)))
            (export "ok" (type $ok (eq $ok-def)))
            (type $set-def (record (field "table" string) (field "data-json" string)
                {"" if legacy else field}))
            (export "set-request" (type $request (eq $set-def)))
            (export "storage-set" (func (param "request" $request) (result $ok)))
            {"" if legacy else imports}))
        (core module $memory
            (memory (export "memory") 1)
            (data (i32.const 8) "threads")
            (data (i32.const 16)
                "{{\\22id\\22:\\22item\\22,\\22title\\22:\\22claimed\\22}}")
            (data (i32.const 48) "\\38\\00\\00\\00\\02\\00\\00\\00{{}}")
            (global $heap (mut i32) (i32.const 64))
            (func (export "realloc") (param i32 i32 i32 i32) (result i32)
                global.get $heap global.get $heap local.get 3 i32.add global.set $heap))
        (core instance $memory (instantiate $memory))
        (alias core export $memory "memory" (core memory $mem))
        (alias core export $memory "realloc" (core func $alloc))
        (alias export $host "storage-set" (func $set))
        (core func $set (canon lower (func $set) (memory $mem)))
        {"" if legacy else lower}
        (core module $guest
            (import "host" "memory" (memory 1))
            (import "host" "set" (func $set (param i32 i32 i32 i32
                {"" if legacy else "i32 i32 i32"}) (result i32)))
            {"" if legacy else functions}
            (func (export "run") (param i32 i32) (result i32)
                {"" if legacy else "i32.const 0 call $start"}
                i32.const 8 i32.const 7 i32.const 16 i32.const 31
                {"" if legacy else "i32.const 1 " + tx}
                call $set drop
                {last}
                i32.const 48))
        (core instance $guest (instantiate $guest (with "host" (instance
            (export "memory" (memory $mem)) (export "set" (func $set))
            {"" if legacy else exports}))))
        (func (export "run") (param "payload" string) (result string)
            (canon lift (core func $guest "run") (memory $mem) (realloc $alloc))))""")
