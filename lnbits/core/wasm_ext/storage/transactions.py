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

_COMMIT_CONFIRMATION_SECONDS = 1.0
_CLEANUP_WAIT_SECONDS = 1.0
# Keep a strong reference even after the invocation has returned.
_pending_cleanups: set[asyncio.Task[bool]] = set()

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


@dataclass(kw_only=True)
class _StorageWrite:
    conn: Connection
    resources: AsyncExitStack
    commit_started: bool = False
    commit_task: asyncio.Task[None] | None = None


@dataclass(kw_only=True)
class StorageTransaction(_StorageWrite):
    id: str
    transaction: AsyncTransaction
    lock: asyncio.Lock
    started: float
    deadline: float
    watchdog: asyncio.Task[None]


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
        self._write: _StorageWrite | None = None
        self._serial = asyncio.Lock()
        self._closed = False
        self._timeout: asyncio.Timeout | None = None

    @property
    def active(self) -> StorageTransaction | None:
        return self._write if isinstance(self._write, StorageTransaction) else None

    @property
    def conn(self) -> Connection | None:
        return self._write.conn if self._write else None

    async def start(self) -> str:
        if not self.owner_id:
            raise PermissionError("Storage transactions require an owner context.")
        async with self._prepare_write(self.owner_id) as (lock, resources):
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

            conn = await self._open_connection(resources, deadline)
            transaction = conn.conn.begin()
            await transaction.start()
            resources.push_async_callback(transaction.close)
            await begin_storage_transaction(conn)
            await prepare_transaction_operation(conn, deadline)
            if self._closed or time.monotonic() >= deadline:
                raise TimeoutError("Storage deadline exceeded.")
            tx_id = str(uuid4())
            self._write = StorageTransaction(
                id=tx_id,
                conn=conn,
                transaction=transaction,
                lock=lock,
                started=started,
                deadline=deadline,
                resources=resources,
                watchdog=asyncio.create_task(self._expire(tx_id, deadline)),
            )
            return tx_id

    @asynccontextmanager
    async def write(self, owner_id: str) -> AsyncIterator[None]:
        if self.active:
            if owner_id != self.owner_id:
                raise PermissionError("Storage transaction owner mismatch.")
            yield
            return

        async with self._prepare_write(owner_id) as (_, resources):
            # Defer the implicit transaction's commit until we can protect it.
            conn = await self._open_connection(resources)
            self._write = _StorageWrite(conn=conn, resources=resources)
        yield
        await self.finish(commit=True)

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
        if not self._write:
            raise ValueError("No active storage transaction.")
        if commit:
            await self._commit(self._write)
        finished = await self._finish()
        if not commit and not finished:
            raise ValueError("WASM storage rollback could not be confirmed.")

    async def abort(self, reason: str) -> None:
        async with self._serial:
            await self._finish(reason)

    async def close(self) -> None:
        self._closed = True
        if self._timeout and not self._timeout.expired():
            self._timeout.reschedule(asyncio.get_running_loop().time())
        try:
            async with asyncio.timeout(_CLEANUP_WAIT_SECONDS):
                await self.abort("invocation ended")
        except TimeoutError:
            logger.warning(
                "WASM storage cleanup still pending for {}", self.extension_id
            )

    async def _open_connection(
        self, resources: AsyncExitStack, deadline: float | None = None
    ) -> Connection:
        db = Database(f"ext_{self.extension_id}")
        if deadline is not None:
            configure_transaction_database(db, deadline, _COMMIT_CONFIRMATION_SECONDS)
        # A failed __aenter__ can itself be draining a connection. Wait for it
        # before unwinding the stack, even if the caller has stopped waiting.
        opening = asyncio.create_task(
            resources.enter_async_context(storage_connection(db))
        )
        try:
            initialized = await asyncio.shield(opening)
        except asyncio.CancelledError:
            resources.push_async_callback(
                asyncio.gather, opening, return_exceptions=True
            )
            raise
        return Connection(
            initialized.conn, db.type, db.name, db.schema, auto_commit=False
        )

    async def _commit(self, tx: _StorageWrite) -> None:
        caller = asyncio.current_task()
        connection = tx.conn.conn.sync_connection
        deadline = (
            tx.deadline
            if isinstance(tx, StorageTransaction)
            else self.execution_deadline
        )

        # SQLAlchemy fires this event immediately before calling the driver.
        # Until then a timeout or cancellation can still prevent the commit.
        def before_commit(_connection):
            now = time.monotonic()
            if (
                self._closed
                or self._write is not tx
                or (deadline is not None and now >= deadline)
            ):
                raise TimeoutError("Storage deadline exceeded.")
            if caller and caller.cancelling():
                raise asyncio.CancelledError
            if self._timeout:
                wait = _COMMIT_CONFIRMATION_SECONDS
                if self.execution_deadline is not None:
                    wait = min(wait, self.execution_deadline - now)
                self._timeout.reschedule(asyncio.get_running_loop().time() + wait)
            tx.commit_started = True

        async def submit() -> None:
            event.listen(connection, "commit", before_commit)
            try:
                if isinstance(tx, StorageTransaction):
                    await tx.transaction.commit()
                else:
                    await tx.conn.conn.commit()
            finally:
                event.remove(connection, "commit", before_commit)

        tx.commit_task = asyncio.create_task(submit())
        try:
            await asyncio.shield(tx.commit_task)
        except asyncio.CancelledError:
            if not tx.commit_started:
                tx.commit_task.cancel()
            raise

    async def _handle_failure(self, exc: BaseException) -> None:
        if self._write and self._write.commit_started:
            logger.warning(
                "WASM storage commit outcome unknown for {}", self.extension_id
            )
            await self._finish()
            if isinstance(exc, asyncio.CancelledError):
                return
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

    @asynccontextmanager
    async def _prepare_write(
        self, owner_id: str
    ) -> AsyncIterator[tuple[asyncio.Lock, AsyncExitStack]]:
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
        # On success the write owns the stack. On failure it may already
        # hold a connection and transaction that need bounded cleanup.
        resources = AsyncExitStack()
        resources.callback(lock.release)
        try:
            yield lock, resources
        except BaseException:
            await self._cleanup(resources)
            raise

    async def _expire(self, tx_id: str, deadline: float) -> None:
        await asyncio.sleep(max(0, deadline - time.monotonic()))
        async with self._serial:
            if self.active and self.active.id == tx_id:
                await self._finish("timeout")

    async def _finish(self, reason: str | None = None) -> bool:
        tx = self._write
        if not tx:
            return True
        self._write = None
        if (
            isinstance(tx, StorageTransaction)
            and tx.watchdog is not asyncio.current_task()
        ):
            tx.watchdog.cancel()
        pending = False
        if tx.commit_task and not tx.commit_task.done():
            # A queued SQLite commit can still run after the caller times out.
            pending = True
            tx.resources.push_async_callback(
                asyncio.gather, tx.commit_task, return_exceptions=True
            )
        # Return ordinary writes as soon as the database confirms them. Slow
        # disposal must not consume the guest's remaining execution time.
        background = tx.commit_started and (
            pending or not isinstance(tx, StorageTransaction)
        )
        return await self._cleanup(tx.resources, reason, background=background)

    async def _cleanup(
        self,
        resources: AsyncExitStack,
        reason: str | None = None,
        *,
        background: bool = False,
    ) -> bool:
        # A storage deadline must not change a confirmed commit or mask a
        # setup error while we wait for the connection to close.
        if self._timeout and not self._timeout.expired():
            self._timeout.reschedule(None)
        self._timeout = None
        cleanup = asyncio.create_task(
            _close_transaction(resources, self.extension_id, reason)
        )
        _pending_cleanups.add(cleanup)
        cleanup.add_done_callback(_pending_cleanups.discard)
        if background:
            return False
        # A driver can also stall during rollback or connection disposal.
        _, pending = await asyncio.wait({cleanup}, timeout=_CLEANUP_WAIT_SECONDS)
        if pending:
            logger.warning(
                "WASM storage cleanup still pending for {}", self.extension_id
            )
            return False
        return cleanup.result()


async def _close_transaction(
    resources: AsyncExitStack,
    extension_id: str,
    reason: str | None,
) -> bool:
    try:
        await resources.aclose()
    except Exception:
        logger.warning("WASM storage cleanup failed for {}", extension_id)
        return False
    if reason:
        logger.warning(
            "WASM storage transaction ended without commit for {} ({})",
            extension_id,
            reason,
        )
    return True
