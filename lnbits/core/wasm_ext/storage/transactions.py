from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4
from weakref import WeakValueDictionary

from loguru import logger
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncTransaction

from lnbits.db import Connection, Database
from lnbits.settings import settings

from .crud import (
    begin_storage_transaction,
    configure_transaction_database,
    prepare_transaction_operation,
    storage_connection,
)

_owner_locks: WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, str, str | None, bool], asyncio.Lock
] = WeakValueDictionary()


def owner_lock(
    extension_id: str, owner_id: str | None, *, sync_export: bool = False
) -> asyncio.Lock:
    # Sync exports serialize with each other for the entire invocation. Writes
    # serialize with transactions only, even when called from a sync export.
    key = (asyncio.get_running_loop(), extension_id, owner_id, sync_export)
    lock = _owner_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _owner_locks[key] = lock
    return lock


@dataclass
class StorageTransaction:
    id: str
    conn: Connection
    transaction: AsyncTransaction
    lock: asyncio.Lock
    started: float
    deadline: float
    resources: AsyncExitStack
    watchdog: asyncio.Task[None]
    commit_started: bool = False


class StorageSession:
    """One invocation's storage state. Only the event loop touches the connection."""

    def __init__(
        self, extension_id: str, owner_id: str | None, limits: dict[str, int]
    ) -> None:
        self.extension_id = extension_id
        self.owner_id = owner_id
        self.limits = limits
        execution_ms = limits.get("wasm_runtime_max_execution_ms", 0)
        self.execution_deadline = (
            time.monotonic() + execution_ms / 1000 if execution_ms else None
        )
        self.active: StorageTransaction | None = None
        self._serial = asyncio.Lock()
        self._closed = False
        self._timeout: asyncio.Timeout | None = None

    @property
    def conn(self) -> Connection | None:
        return self.active.conn if self.active else None

    async def start(self) -> str:
        if not self.owner_id:
            raise PermissionError("Storage transactions require an owner context.")
        async with AsyncExitStack() as resources:
            lock = await self._acquire(self.owner_id)
            resources.callback(lock.release)
            started = time.monotonic()
            duration = self.limits.get(
                "wasm_runtime_transaction_timeout_ms",
                settings.wasm_runtime_transaction_timeout_ms,
            )
            if not 1 <= duration <= 3000:
                raise ValueError("Invalid storage transaction timeout.")
            deadline = started + duration / 1000
            if self.execution_deadline is not None:
                deadline = min(deadline, self.execution_deadline)
            if self._closed or started >= deadline:
                raise TimeoutError("Storage deadline exceeded.")
            if self._timeout:
                self._timeout.reschedule(
                    asyncio.get_running_loop().time() + deadline - started
                )

            db = Database(f"ext_{self.extension_id}")
            configure_transaction_database(db, deadline)
            initialized = await resources.enter_async_context(storage_connection(db))
            conn = Connection(
                initialized.conn, db.type, db.name, db.schema, auto_commit=False
            )
            transaction = conn.conn.begin()
            await transaction.start()
            resources.push_async_callback(transaction.close)
            await begin_storage_transaction(conn)
            await prepare_transaction_operation(conn, deadline)
            if self._closed or time.monotonic() >= deadline:
                raise TimeoutError("Storage deadline exceeded.")
            tx_id = str(uuid4())
            self.active = StorageTransaction(
                tx_id,
                conn,
                transaction,
                lock,
                started,
                deadline,
                resources.pop_all(),
                asyncio.create_task(self._expire(tx_id, deadline)),
            )
            return tx_id

    @asynccontextmanager
    async def write(self, owner_id: str) -> AsyncIterator[None]:
        if self.active:
            if owner_id != self.owner_id:
                raise PermissionError("Storage transaction owner mismatch.")
            yield
        else:
            lock = await self._acquire(owner_id)
            try:
                yield
            finally:
                lock.release()

    @asynccontextmanager
    async def operation(self, method_id: str, tx_id: str | None) -> AsyncIterator[None]:
        # A timeout/stop must never roll back or release a lock under a query.
        async with self._serial:
            try:
                tx = self.active
                if self._closed:
                    raise PermissionError("WASM invocation has stopped.")
                if tx and method_id == "storage.start_transaction":
                    raise ValueError("Nested storage transactions are not allowed.")
                if tx_id != (tx.id if tx else None):
                    raise ValueError("Invalid or missing storage transaction ID.")
                deadline = tx.deadline if tx else self.execution_deadline
                remaining = deadline - time.monotonic() if deadline else None
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("Storage deadline exceeded.")
                async with asyncio.timeout(remaining) as timeout:
                    self._timeout = timeout
                    if tx and method_id != "storage.rollback_transaction":
                        await prepare_transaction_operation(
                            tx.conn,
                            tx.deadline,
                            committing=method_id == "storage.commit_transaction",
                        )
                        if time.monotonic() >= tx.deadline or self._closed:
                            raise TimeoutError("Storage deadline exceeded.")
                    yield
            except BaseException as exc:
                self._timeout = None
                await self._handle_failure(exc)
                raise
            finally:
                self._timeout = None

    async def finish(self, *, commit: bool) -> None:
        if not self.active:
            raise ValueError("No active storage transaction.")
        if commit:
            await self._commit(self.active)
        elif self._timeout:
            self._timeout.reschedule(None)
        self._timeout = None
        await self._finish()

    async def abort(self, reason: str) -> None:
        async with self._serial:
            await self._finish(reason)

    async def close(self) -> None:
        self._closed = True
        if self._timeout and not self._timeout.expired():
            self._timeout.reschedule(asyncio.get_running_loop().time())
        await self.abort("invocation ended")

    async def _commit(self, tx: StorageTransaction) -> None:
        caller = asyncio.current_task()
        connection = tx.conn.conn.sync_connection

        # SQLAlchemy fires this event immediately before calling the driver.
        # Until then a timeout or cancellation can still prevent the commit.
        def before_commit(_connection):
            if self._closed or time.monotonic() >= tx.deadline:
                raise TimeoutError("Storage deadline exceeded.")
            if caller and caller.cancelling():
                raise asyncio.CancelledError
            if self._timeout:
                self._timeout.reschedule(None)
                self._timeout = None
            tx.commit_started = True

        event.listen(connection, "commit", before_commit)
        try:
            worker = asyncio.create_task(tx.transaction.commit())
            cancelled = False
            # A queued SQLite commit can succeed even if its waiter is cancelled.
            # Keep the owner lock until the driver reports the outcome.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    cancelled = True
                    if not tx.commit_started:
                        worker.cancel()
            worker.result()
        finally:
            event.remove(connection, "commit", before_commit)
        if cancelled:
            await self._finish()
            raise asyncio.CancelledError

    async def _handle_failure(self, exc: BaseException) -> None:
        if self.active and self.active.commit_started:
            logger.warning(
                "WASM storage commit outcome unknown for {}", self.extension_id
            )
            await self._finish()
            raise ValueError(
                "WASM storage commit outcome is unknown. "
                "Check stored data before retrying."
            ) from None
        timed_out = isinstance(exc, TimeoutError) or (
            self.active is not None and time.monotonic() >= self.active.deadline
        )
        if timed_out and not self.active:
            logger.warning("WASM storage timeout for {}", self.extension_id)
        await self._finish("timeout" if timed_out else "storage failure")
        if isinstance(exc, asyncio.CancelledError):
            return
        if timed_out:
            raise ValueError("WASM storage transaction timed out.") from None
        if isinstance(exc, SQLAlchemyError):
            raise ValueError("WASM storage database operation failed.") from None

    async def _acquire(self, owner_id: str) -> asyncio.Lock:
        lock = owner_lock(self.extension_id, owner_id)
        wait_ms = self.limits.get(
            "wasm_runtime_transaction_lock_timeout_ms",
            settings.wasm_runtime_transaction_lock_timeout_ms,
        )
        try:
            async with asyncio.timeout(wait_ms / 1000):
                await lock.acquire()
        except TimeoutError:
            raise ValueError("WASM storage lock acquisition timed out.") from None
        return lock

    async def _expire(self, tx_id: str, deadline: float) -> None:
        await asyncio.sleep(max(0, deadline - time.monotonic()))
        async with self._serial:
            if self.active and self.active.id == tx_id:
                await self._finish("timeout")

    async def _finish(self, reason: str | None = None) -> None:
        tx = self.active
        if not tx:
            return
        if tx.watchdog is not asyncio.current_task():
            tx.watchdog.cancel()
        if reason:
            logger.warning(
                "Rolling back WASM storage transaction for {} ({})",
                self.extension_id,
                reason,
            )
        try:
            # Close rolls back any uncommitted SQLAlchemy transaction, then
            # closes the connection and finally releases the writer lock.
            await asyncio.shield(tx.resources.aclose())
        finally:
            self.active = None
