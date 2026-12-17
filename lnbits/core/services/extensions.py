import asyncio
import importlib
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock
from typing import Any
from uuid import uuid4
from weakref import WeakValueDictionary

from loguru import logger

from lnbits.core import core_app_extra
from lnbits.core.crud import (
    create_installed_extension,
    delete_installed_extension,
    get_db_version,
    get_installed_extension,
    get_installed_extensions_count,
    update_installed_extension_state,
)
from lnbits.core.crud.extensions import (
    create_wasm_invocation,
    delete_old_wasm_invocations,
    get_installed_extensions,
    get_wasm_invocation,
    mark_stale_wasm_invocations,
    update_installed_extension,
    update_installed_extension_wasm_runtime_limits,
    update_wasm_invocation,
)
from lnbits.core.crud.extensions import (
    get_wasm_invocation_stats as get_wasm_invocation_stats_crud,
)
from lnbits.core.crud.extensions import (
    get_wasm_invocations as get_wasm_invocations_crud,
)
from lnbits.core.crud.scheduler import delete_namespace_schedules
from lnbits.core.helpers import clear_extension_module_cache, migrate_extension_database
from lnbits.core.services.scheduler import scheduler
from lnbits.core.wasm_ext.api.inbound_websockets import inbound_websockets
from lnbits.core.wasm_ext.api.outbound_websockets import outbound_websockets
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.storage.transactions import StorageSession
from lnbits.core.wasm_ext.wasm.component import (
    WasmCompilationError,
    warm_wasm_extension,
)
from lnbits.core.wasm_ext.wasm.config import parse_wasm_extension_config
from lnbits.core.wasm_ext.wasm.loader import is_wasm_extension_id, load_wasm_extension
from lnbits.core.wasm_ext.wasm.scheduler import ensure_wasm_extension_schedules
from lnbits.db import Connection
from lnbits.settings import WasmRuntimeLimits, settings
from lnbits.utils.error import safe_error_message

from ..models.extensions import (
    LNURL_ADDRESS_HANDLER,
    Extension,
    ExtensionConfig,
    ExtensionMeta,
    ExtensionPermission,
    ExtensionRelease,
    InstallableExtension,
    WasmInvocation,
    WasmInvocationStats,
)

_WASM_INVOCATION_CLEANUP_INTERVAL = timedelta(hours=1)
WASM_RUNTIME_LIMIT_FIELDS = tuple(WasmRuntimeLimits.model_fields.keys())


@dataclass
class WasmInvocationHandle:
    invocation: WasmInvocation
    engine: Any | None = None
    store: Any | None = None
    runtime_limits: dict[str, int] | None = None
    storage: StorageSession | None = None
    host_task: asyncio.Task | None = None
    stop_requested: bool = False
    stop_reason: str | None = None


_wasm_invocation_lock = RLock()
_extension_locks: WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, str], asyncio.Lock
] = WeakValueDictionary()
_wasm_invocation_ready_lock = asyncio.Lock()
_wasm_invocation_handles: dict[str, WasmInvocationHandle] = {}
_wasm_capacity_changed = asyncio.Event()
_wasm_invocations_marked_stale = False
_wasm_invocations_last_cleanup_at: datetime | None = None


class ExtensionPreflightError(ValueError):
    """The candidate was rejected before changing the installed extension."""


class WasmInvocationCapacityError(ValueError):
    def __init__(self, message: str):
        super().__init__(message)
        # A release between rejection and waiting must still wake the caller.
        self.capacity_changed = _wasm_capacity_changed


def notify_wasm_capacity_changed() -> None:
    global _wasm_capacity_changed
    _wasm_capacity_changed.set()
    _wasm_capacity_changed = asyncio.Event()


def wasm_runtime_limit_defaults() -> dict[str, int]:
    return {field: int(getattr(settings, field)) for field in WASM_RUNTIME_LIMIT_FIELDS}


def validate_wasm_runtime_limit_overrides(
    limits: Mapping[str, Any] | None,
    *,
    strict: bool = True,
) -> dict[str, int]:
    if not limits:
        return {}

    validated: dict[str, int] = {}
    for field, raw_value in limits.items():
        if field not in WASM_RUNTIME_LIMIT_FIELDS:
            if strict:
                raise ValueError(f"Unknown WASM runtime limit field '{field}'.")
            continue

        value = _validate_wasm_runtime_limit_value(field, raw_value, strict=strict)
        if value is None:
            continue
        validated[field] = value

    return validated


def _validate_wasm_runtime_limit_value(
    field: str,
    raw_value: Any,
    *,
    strict: bool,
) -> int | None:
    if raw_value is None or raw_value == "":
        return None
    if isinstance(raw_value, bool):
        return _invalid_wasm_runtime_limit(field, strict, "must be an integer")
    if isinstance(raw_value, str):
        raw_value = raw_value.strip()
        if raw_value == "":
            return None
        if not raw_value.isdecimal():
            return _invalid_wasm_runtime_limit(field, strict, "must be an integer")
    if isinstance(raw_value, float) and not raw_value.is_integer():
        return _invalid_wasm_runtime_limit(field, strict, "must be an integer")

    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        return _invalid_wasm_runtime_limit(
            field,
            strict,
            "must be an integer",
            exc=exc,
        )
    return _validate_wasm_runtime_limit_range(field, value, strict)


def _validate_wasm_runtime_limit_range(
    field: str, value: int, strict: bool
) -> int | None:
    if field == "wasm_runtime_transaction_timeout_ms" and not 1 <= value <= 3_000:
        return _invalid_wasm_runtime_limit(field, strict, "must be between 1 and 3000")
    if field == "wasm_runtime_transaction_lock_timeout_ms" and value < 1:
        return _invalid_wasm_runtime_limit(field, strict, "must be positive")
    if value < 0:
        return _invalid_wasm_runtime_limit(field, strict, "cannot be negative")
    return value


def _invalid_wasm_runtime_limit(
    field: str,
    strict: bool,
    message: str,
    *,
    exc: Exception | None = None,
) -> int | None:
    if not strict:
        return None
    error = ValueError(f"WASM runtime limit '{field}' {message}.")
    if exc:
        raise error from exc
    raise error


def resolve_wasm_runtime_limits(
    installed_extension: InstallableExtension | None = None,
) -> dict[str, int]:
    limits = wasm_runtime_limit_defaults()
    if installed_extension:
        limits.update(
            validate_wasm_runtime_limit_overrides(
                installed_extension.wasm_runtime_limits,
                strict=False,
            )
        )
    return limits


async def get_wasm_runtime_limits_for_extension(ext_id: str) -> dict[str, int]:
    installed_extension = await get_installed_extension(ext_id)
    return resolve_wasm_runtime_limits(installed_extension)


async def update_wasm_extension_runtime_limits(
    ext_id: str,
    limits: Mapping[str, Any] | None,
) -> dict[str, int]:
    installed_extension = await get_installed_extension(ext_id)
    if not installed_extension:
        raise ValueError(f"Extension '{ext_id}' is not installed.")
    if not installed_extension.is_wasm:
        raise ValueError(f"Extension '{ext_id}' is not a WASM extension.")

    validated_limits = validate_wasm_runtime_limit_overrides(limits)
    await update_installed_extension_wasm_runtime_limits(
        ext_id=ext_id,
        limits=validated_limits,
    )
    notify_wasm_capacity_changed()
    return validated_limits


def extension_lock(ext_id: str) -> asyncio.Lock:
    # Keep lifecycle operations separate from guest storage locks. Stopping an
    # extension may need to drain an invocation that holds a storage lock.
    key = (asyncio.get_running_loop(), ext_id)
    return _extension_locks.setdefault(key, asyncio.Lock())


async def install_extension(
    ext_info: InstallableExtension,
    skip_download: bool | None = False,
    granted_permissions: list[ExtensionPermission] | None = None,
    allow_admin_policy_overrides: bool = False,
    stop_background_work: bool = True,
) -> Extension:

    ext_info.meta = ext_info.meta or ExtensionMeta()

    if (
        ext_info.meta.installed_release
        and not ext_info.meta.installed_release.is_version_compatible
    ):
        raise ValueError("Incompatible extension version")

    installed_ext = await get_installed_extension(ext_info.id)
    if installed_ext and installed_ext.meta:
        ext_info.meta.payments = installed_ext.meta.payments
        ext_info.meta.lightning_address_pending = (
            installed_ext.meta.lightning_address_pending
        )
    if installed_ext:
        ext_info.wasm_runtime_limits = installed_ext.wasm_runtime_limits

    await check_extensions_limit(installed_ext)

    archive = (
        nullcontext()
        if skip_download
        else _stage_extension_archive(ext_info, installed_ext)
    )
    async with archive:
        is_wasm = _preflight_install(
            ext_info, granted_permissions, skip_download, allow_admin_policy_overrides
        )
        # Keep the old archive until the replacement handler has compiled.
        # Automatic updates already reserved the slot before deactivation.
        extracted = False
        if (
            is_wasm
            and not skip_download
            and installed_ext
            and _active_address_handler(installed_ext)
            and not ext_info.meta.lightning_address_pending
        ):
            ext_info.meta.lightning_address_pending = True
            await _reserve_address_handler(installed_ext)
            await _extract_wasm_archive(ext_info, restore_handler=True)
            extracted = True

    if not is_wasm:
        ext_info.extract_archive()
    elif not extracted:
        await _extract_wasm_archive(ext_info)

    db_version = await get_db_version(ext_info.id)
    await migrate_extension_database(ext_info, db_version)

    # if the extensions does not exist in the installed extensions table, create it
    # if it does exist, it will be activated later in the code
    if not installed_ext:
        await create_installed_extension(ext_info)
    else:
        await update_installed_extension(ext_info)

    if installed_ext and stop_background_work:
        await stop_extension_background_work(ext_info.id)

    return Extension.from_installable_ext(ext_info)


async def auto_update_extensions(*, reload_active: bool = False) -> None:
    if (
        reload_active and settings.lnbits_autoupdate_extensions_interval_hours == 0
    ) or settings.lnbits_extensions_deactivate_all:
        return

    for ext in await get_installed_extensions():
        if not settings.lnbits_running:
            return
        try:
            release = await ext.find_latest_compatible_release()
            if not release:
                continue
            async with extension_lock(ext.id):
                if settings.address_handler_reserved(ext.id):
                    continue
                await _apply_extension_update(ext, release, reload_active)
                logger.info(f"Updated extension {ext.id} to {release.version}.")
        except Exception:
            logger.warning(f"Could not automatically update extension '{ext.id}'.")


async def check_extensions_limit(installed_ext: InstallableExtension | None = None):
    if settings.lnbits_max_extensions == 0 or installed_ext:
        return

    extensions_count = await get_installed_extensions_count()
    if extensions_count >= settings.lnbits_max_extensions:
        raise ValueError("Max amount of extensions have been installed")


async def ensure_wasm_invocation_monitoring_ready() -> None:
    global _wasm_invocations_last_cleanup_at, _wasm_invocations_marked_stale

    async with _wasm_invocation_ready_lock:
        now = _now()
        if not _wasm_invocations_marked_stale:
            await mark_stale_wasm_invocations()
            _wasm_invocations_marked_stale = True

        if (
            _wasm_invocations_last_cleanup_at is None
            or now - _wasm_invocations_last_cleanup_at
            >= _WASM_INVOCATION_CLEANUP_INTERVAL
        ):
            _wasm_invocations_last_cleanup_at = now
            await delete_old_wasm_invocations(
                settings.lnbits_wasm_invocation_retention_days
            )


async def start_wasm_invocation(
    *,
    extension_id: str,
    export_name: str,
    trigger_type: str = "unknown",
    user_id: str | None = None,
    wallet_id: str | None = None,
    request_id: str | None = None,
    method: str | None = None,
    path: str | None = None,
    event_type: str | None = None,
    payment_hash: str | None = None,
    checking_id: str | None = None,
    request_bytes: int | None = None,
    context: dict | None = None,
    runtime_limits: dict[str, int] | None = None,
) -> WasmInvocation:
    await ensure_wasm_invocation_monitoring_ready()

    invocation = WasmInvocation(
        id=uuid4().hex,
        extension_id=extension_id,
        export_name=export_name,
        trigger_type=trigger_type,
        user_id=user_id,
        wallet_id=wallet_id,
        request_id=request_id,
        method=method,
        path=path,
        event_type=event_type,
        payment_hash=payment_hash,
        checking_id=checking_id,
        request_bytes=request_bytes,
        context=_safe_wasm_invocation_context(context or {}),
    )
    # Reserve before the database await so concurrent starts see each other.
    with _wasm_invocation_lock:
        _check_wasm_invocation_concurrency(
            extension_id=extension_id, user_id=user_id, limits=runtime_limits
        )
        _wasm_invocation_handles[invocation.id] = WasmInvocationHandle(
            invocation,
            runtime_limits=runtime_limits,
        )
    try:
        await create_wasm_invocation(invocation)
    except BaseException:
        _release_wasm_invocation(invocation.id)
        raise
    return invocation


def attach_wasm_invocation_storage(invocation_id: str, storage: StorageSession) -> None:
    with _wasm_invocation_lock:
        handle = _wasm_invocation_handles.get(invocation_id)
        if handle:
            if handle.stop_requested:
                raise PermissionError("WASM invocation was stopped.")
            handle.storage = storage


def attach_wasm_invocation_runtime(
    invocation_id: str,
    *,
    engine: Any,
    store: Any,
) -> None:
    with _wasm_invocation_lock:
        handle = _wasm_invocation_handles.get(invocation_id)
        if not handle:
            return
        handle.engine = engine
        handle.store = store
        if handle.stop_requested:
            _interrupt_wasm_invocation(handle)


def record_wasm_invocation_host_call(
    invocation_id: str | None,
    method_id: str,
) -> None:
    if not invocation_id:
        return

    with _wasm_invocation_lock:
        handle = _wasm_invocation_handles.get(invocation_id)
        if not handle:
            return

        invocation = handle.invocation
        invocation.host_call_count += 1
        category = _wasm_host_call_category(method_id)
        if category == "http":
            invocation.http_call_count += 1
        elif category == "storage":
            invocation.storage_call_count += 1
        elif category == "wallet":
            invocation.wallet_call_count += 1

        _check_wasm_host_call_limit(invocation, category, handle.runtime_limits)


@contextmanager
def cancellable_wasm_host_call(
    invocation_id: str | None,
) -> Iterator[WasmInvocation | None]:
    # The guest thread waits synchronously for one host call at a time.
    # Interrupting Wasmtime alone cannot cancel that call on the event loop.
    if not invocation_id:
        yield None
        return
    with _wasm_invocation_lock:
        handle = _wasm_invocation_handles.get(invocation_id)
        if not handle or handle.stop_requested:
            raise PermissionError("WASM invocation has stopped.")
        handle.host_task = asyncio.current_task()
    try:
        yield handle.invocation
    finally:
        with _wasm_invocation_lock:
            handle.host_task = None


async def stop_wasm_invocation(
    invocation_id: str,
    *,
    reason: str = "Stopped by admin.",
) -> bool:
    interrupted = False
    with _wasm_invocation_lock:
        handle = _wasm_invocation_handles.get(invocation_id)
        if handle:
            handle.stop_requested = True
            handle.stop_reason = reason
            handle.invocation.stop_reason = reason
            if handle.host_task:
                handle.host_task.cancel()
            interrupted = _interrupt_wasm_invocation(handle)

    if handle and handle.storage:
        await handle.storage.close()
    invocation = await get_wasm_invocation(invocation_id)
    if invocation and invocation.status == "running":
        invocation.stop_reason = reason
        await update_wasm_invocation(invocation)

    return interrupted


async def stop_wasm_extension_invocations(
    extension_id: str,
    *,
    reason: str = "Extension deactivated.",
) -> int:
    with _wasm_invocation_lock:
        invocation_ids = [
            invocation_id
            for invocation_id, handle in _wasm_invocation_handles.items()
            if handle.invocation.extension_id == extension_id
            and not handle.stop_requested
        ]

    # Signal all owners before waiting for a slow database operation to drain.
    await asyncio.gather(
        *(
            stop_wasm_invocation(invocation_id, reason=reason)
            for invocation_id in invocation_ids
        )
    )

    return len(invocation_ids)


def wasm_invocation_stop_requested(invocation_id: str) -> bool:
    with _wasm_invocation_lock:
        handle = _wasm_invocation_handles.get(invocation_id)
        return bool(handle and handle.stop_requested)


def get_wasm_invocation_stop_reason(invocation_id: str) -> str | None:
    with _wasm_invocation_lock:
        handle = _wasm_invocation_handles.get(invocation_id)
        return handle.stop_reason if handle else None


async def finish_wasm_invocation(
    invocation_id: str,
    *,
    status: str,
    response_bytes: int | None = None,
    memory_peak_bytes: int | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
    stop_reason: str | None = None,
) -> None:
    handle = _release_wasm_invocation(invocation_id)

    invocation = (
        handle.invocation if handle else await get_wasm_invocation(invocation_id)
    )
    if not invocation:
        return

    reason = stop_reason or (handle.stop_reason if handle else None)
    if handle and handle.stop_requested and status == "failed":
        status = "stopped"
        reason = reason or "Stopped by admin."

    finished_at = _now()
    invocation.status = status
    invocation.finished_at = finished_at
    invocation.duration_ms = max(
        0, int((finished_at - invocation.started_at).total_seconds() * 1000)
    )
    invocation.response_bytes = response_bytes
    invocation.memory_peak_bytes = memory_peak_bytes
    invocation.error_type = error_type
    invocation.error_message = safe_error_message(error_message)
    invocation.stop_reason = reason

    await update_wasm_invocation(invocation)


def get_current_wasm_invocations(
    extension_id: str | None = None,
) -> list[WasmInvocation]:
    with _wasm_invocation_lock:
        invocations = []
        for handle in _wasm_invocation_handles.values():
            if extension_id and handle.invocation.extension_id != extension_id:
                continue
            invocation = handle.invocation.model_copy(deep=True)
            if handle.stop_requested and invocation.status == "running":
                invocation.status = "stopping"
                invocation.stop_reason = handle.stop_reason
            invocations.append(invocation)

    return sorted(
        invocations, key=lambda invocation: invocation.started_at, reverse=True
    )


def _check_wasm_invocation_concurrency(
    *,
    extension_id: str,
    user_id: str | None,
    limits: dict[str, int] | None,
) -> None:
    if not limits:
        return

    handles = _wasm_invocation_handles.values()
    if _wasm_limit_exceeded(
        limits["wasm_runtime_max_concurrent_invocations"], len(handles) + 1
    ):
        raise WasmInvocationCapacityError(
            "WASM runtime has too many active invocations."
        )

    extension_invocations = sum(
        1 for handle in handles if handle.invocation.extension_id == extension_id
    )
    if _wasm_limit_exceeded(
        limits["wasm_runtime_max_concurrent_invocations_per_extension"],
        extension_invocations + 1,
    ):
        raise WasmInvocationCapacityError(
            f"WASM extension '{extension_id}' has too many active invocations."
        )

    if user_id and _wasm_limit_exceeded(
        limits["wasm_runtime_max_concurrent_invocations_per_user"],
        sum(1 for handle in handles if handle.invocation.user_id == user_id) + 1,
    ):
        raise WasmInvocationCapacityError("WASM user has too many active invocations.")


def _check_wasm_host_call_limit(
    invocation: WasmInvocation,
    category: str,
    limits: dict[str, int] | None,
) -> None:
    if not limits:
        return

    if _wasm_limit_exceeded(
        limits["wasm_runtime_max_host_calls"],
        invocation.host_call_count,
    ):
        raise ValueError("WASM host call limit exceeded.")

    category_limits = {
        "http": (
            limits["wasm_runtime_max_http_calls"],
            invocation.http_call_count,
        ),
        "storage": (
            limits["wasm_runtime_max_storage_calls"],
            invocation.storage_call_count,
        ),
        "wallet": (
            limits["wasm_runtime_max_wallet_calls"],
            invocation.wallet_call_count,
        ),
    }
    category_limit = category_limits.get(category)
    if category_limit and _wasm_limit_exceeded(*category_limit):
        raise ValueError(f"WASM {category} host call limit exceeded.")


def _wasm_limit_exceeded(limit: int, value: int) -> bool:
    return limit > 0 and value > limit


async def get_wasm_invocation_history(
    *,
    extension_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[WasmInvocation]:
    await ensure_wasm_invocation_monitoring_ready()
    return await get_wasm_invocations_crud(
        extension_id=extension_id,
        status=status,
        limit=limit,
        offset=offset,
    )


async def get_wasm_invocation_summary(
    *,
    extension_id: str | None = None,
    hours: int = 24,
) -> WasmInvocationStats:
    await ensure_wasm_invocation_monitoring_ready()
    since = _now() - timedelta(hours=max(1, min(hours, 24 * 30)))
    return await get_wasm_invocation_stats_crud(
        extension_id=extension_id,
        since=since,
    )


def _interrupt_wasm_invocation(handle: WasmInvocationHandle) -> bool:
    if not handle.store or not handle.engine:
        return False
    try:
        handle.store.set_epoch_deadline(1)
        handle.engine.increment_epoch()
        return True
    except Exception as exc:
        logger.warning(
            f"Failed to interrupt WASM invocation '{handle.invocation.id}': {exc}"
        )
        return False


def _wasm_host_call_category(method_id: str) -> str:
    if method_id.startswith("http.") or method_id.startswith("extension.api."):
        return "http"
    if method_id.startswith("storage."):
        return "storage"
    if method_id.startswith(("wallet.", "onchain.")):
        return "wallet"
    return "host"


def _safe_wasm_invocation_context(context: dict) -> dict:
    safe_context: dict = {}
    for key, value in context.items():
        if not isinstance(key, str):
            continue
        if value is None or isinstance(value, (bool, int, float)):
            safe_context[key[:64]] = value
        elif isinstance(value, str):
            safe_context[key[:64]] = value[:256]
    return safe_context


def _now() -> datetime:
    return datetime.now(UTC)


async def uninstall_extension(ext_id: str):
    await stop_extension_background_work(ext_id)
    await delete_namespace_schedules(f"extension:{ext_id}")
    core_app_extra.unregister_wasm_ext_routes(ext_id)

    settings.deactivate_extension_paths(ext_id)

    extension = await get_installed_extension(ext_id)
    if extension:
        if extension.is_wasm:
            extension.clean_wasm_extension_files()
        else:
            extension.clean_extension_files()
    await delete_installed_extension(ext_id=ext_id)
    settings.release_address_handler(ext_id)


async def save_address_handler_state(
    ext_id: str, *, active: bool, pending: bool = False
) -> None:
    if not settings.address_handler_reserved(ext_id):
        return
    installed = await get_installed_extension(ext_id)
    if not installed or not installed.meta:
        raise ValueError("Missing address handler metadata.")
    # Write both fields together, even if a failed activation already committed
    # the release before the database call was interrupted.
    installed.active = active
    installed.meta.lightning_address_pending = pending
    await update_installed_extension(installed)
    if not pending:
        settings.release_address_handler(ext_id)


async def activate_extension(ext: Extension):
    if ext.is_wasm:

        await core_app_extra.register_new_wasm_ext_routes(ext.code)
        await update_installed_extension_state(ext_id=ext.code, active=True)
        await _ensure_wasm_extension_schedules(ext)
        return await save_address_handler_state(ext.code, active=True)

    core_app_extra.register_new_ext_routes(ext)
    await update_installed_extension_state(ext_id=ext.code, active=True)
    await start_extension_background_work(ext.code)


async def deactivate_extension(ext_id: str, *, preserve_address: bool = False):
    if is_wasm_extension_id(ext_id):
        await stop_wasm_extension_invocations(ext_id, reason="Extension deactivated.")
    settings.deactivate_extension_paths(ext_id)
    if settings.address_handler_reserved(ext_id):
        await save_address_handler_state(ext_id, active=False, pending=preserve_address)
    else:
        await update_installed_extension_state(ext_id=ext_id, active=False)
    await stop_extension_background_work(ext_id)


async def stop_extension_background_work(ext_id: str) -> bool:
    """
    Stop background work for extension (like asyncio.Tasks, WebSockets, etc).
    Extension must expose a `myextension_stop()` function if it is starting tasks.
    """
    is_wasm = is_wasm_extension_id(ext_id)
    if is_wasm:
        # Upgrades and uninstalls can stop work without deactivating first.
        await stop_wasm_extension_invocations(ext_id, reason="Extension stopped.")
    await inbound_websockets.stop(ext_id)
    await outbound_websockets.stop(ext_id)
    await scheduler.stop_namespace(f"extension:{ext_id}")
    if is_wasm:
        return True

    ext = Extension(code=ext_id, is_valid=True)
    module_name = ext.module_name

    try:
        logger.info(f"Stopping background work for extension '{module_name}'.")
        old_module = importlib.import_module(module_name)

        stop_fn_name = f"{ext_id}_stop"
        if not hasattr(old_module, stop_fn_name):
            raise ValueError(f"No stop function found for '{module_name}'.")

        stop_fn = getattr(old_module, stop_fn_name)
        if stop_fn:
            if asyncio.iscoroutinefunction(stop_fn):
                await stop_fn()
            else:
                stop_fn()
        logger.info(f"Stopped background work for extension '{module_name}'.")
    except Exception as ex:
        logger.warning(f"Failed to stop background work for '{module_name}'.")
        logger.warning(ex)
        return False

    return True


async def start_extension_background_work(ext_id: str) -> bool:
    """
    Start background work for extension (like asyncio.Tasks, WebSockets, etc).
    Extension CAN expose a `myextension_start()` function if it is starting tasks.
    Extension MUST expose a `myextension_stop()` in that case.
    """
    if is_wasm_extension_id(ext_id):
        return False

    ext = Extension(code=ext_id, is_valid=True)
    module_name = ext.module_name

    try:
        logger.info(f"Starting background work for extension '{module_name}'.")
        new_module = importlib.import_module(module_name)
        start_fn_name = f"{ext_id}_start"

        # start function is optional, return False if not found
        if not hasattr(new_module, start_fn_name):
            return False

        start_fn = getattr(new_module, start_fn_name)
        if start_fn:
            if asyncio.iscoroutinefunction(start_fn):
                await start_fn()
            else:
                start_fn()
        logger.info(f"Started background work for extension '{module_name}'.")
        return True
    except Exception as ex:
        logger.warning(f"Failed to start background work for '{module_name}'.")
        logger.warning(ex)
        return False


async def get_valid_extensions(
    include_deactivated: bool | None = True, conn: Connection | None = None
) -> list[Extension]:
    installed_extensions = await get_installed_extensions(conn=conn)
    valid_extensions = [Extension.from_installable_ext(e) for e in installed_extensions]

    if include_deactivated:
        return valid_extensions

    if settings.lnbits_extensions_deactivate_all:
        return []

    return [
        e
        for e in valid_extensions
        if e.code not in settings.lnbits_deactivated_extensions
    ]


async def get_valid_extension(
    ext_id: str, include_deactivated: bool | None = True
) -> Extension | None:
    ext = await get_installed_extension(ext_id)
    if not ext:
        return None

    if include_deactivated:
        return Extension.from_installable_ext(ext)

    if settings.lnbits_extensions_deactivate_all:
        return None

    return Extension.from_installable_ext(ext)


async def _ensure_wasm_extension_schedules(ext):
    try:
        await ensure_wasm_extension_schedules(ext.code)
    except Exception:
        await update_installed_extension_state(ext_id=ext.code, active=False)
        await scheduler.stop_namespace(f"extension:{ext.code}")
        raise
    return


async def _apply_extension_update(
    ext: InstallableExtension, release: ExtensionRelease, reload_active: bool
) -> None:
    try:
        extension = await _auto_update_extension(
            ext, release, reload_active=reload_active
        )
    except WasmCompilationError:
        # Compilation failed before extraction replaced any installed files.
        if settings.address_handler_reserved(ext.id):
            await activate_extension(Extension.from_installable_ext(ext))
        raise
    if reload_active and ext.active:
        try:
            await activate_extension(extension)
        except (Exception, asyncio.CancelledError):
            await deactivate_extension(ext.id, preserve_address=True)
            raise


async def _auto_update_extension(
    ext: InstallableExtension, release: ExtensionRelease, *, reload_active: bool
) -> Extension:
    updated = ext.model_copy(deep=True)
    if updated.meta is None:
        raise ValueError("Installed extension metadata is missing.")
    release = release.model_copy(deep=True)
    payment = ext.find_existing_payment(release.pay_link)
    if payment:
        release.payment_hash = payment.payment_hash
        release.cost_sats = payment.amount
    elif (
        release.pay_link
        and updated.meta.installed_release
        and updated.meta.installed_release.pay_link == release.pay_link
    ):
        release.payment_hash = updated.meta.installed_release.payment_hash
        release.cost_sats = updated.meta.installed_release.cost_sats
    updated.version = release.version
    updated.meta.installed_release = release

    async with _stage_extension_archive(updated, ext):
        current = await get_installed_extension(ext.id)
        if not current or current.meta != ext.meta:
            raise ValueError("Installed extension changed during update.")
        # Downloads can outlast an admin changing activation or permission grants.
        updated.active = ext.active = current.active
        updated.permissions = current.permissions
        permissions = _validate_extension_update(updated)
        if (
            not settings.lnbits_running
            or (
                reload_active
                and settings.lnbits_autoupdate_extensions_interval_hours == 0
            )
            or settings.lnbits_extensions_deactivate_all
        ):
            raise ValueError("Extension auto-update stopped before installation.")
        if _active_address_handler(current):
            if not any(p.id == LNURL_ADDRESS_HANDLER for p in permissions):
                raise ValueError("Removing an address handler requires admin approval.")
            # Persist the reservation before stopping the handler. From here on
            # cancellation or a failed migration can leave partially updated files.
            await _reserve_address_handler(current)
        try:
            return await _install_extension_update(updated, permissions, reload_active)
        except (Exception, asyncio.CancelledError):
            await deactivate_extension(ext.id, preserve_address=True)
            raise


def _active_address_handler(extension: InstallableExtension) -> bool:
    return bool(extension.active) and any(
        p.id == LNURL_ADDRESS_HANDLER for p in extension.permissions
    )


async def _reserve_address_handler(current: InstallableExtension) -> None:
    if not current.meta:
        raise ValueError("Missing address handler metadata.")
    settings.reserve_address_handler(current.id)
    current.meta.lightning_address_pending = True
    try:
        await update_installed_extension(current)
    except (Exception, asyncio.CancelledError):
        # The old routes and files are untouched. Keep serving them if the
        # database confirms the reservation never committed.
        stored = await get_installed_extension(current.id)
        if stored and stored.meta and not stored.meta.lightning_address_pending:
            settings.release_address_handler(current.id)
        raise


@asynccontextmanager
async def _stage_extension_archive(
    updated: InstallableExtension, installed: InstallableExtension | None
) -> AsyncIterator[None]:
    # Keep the installed archive available if preflight rejects an upgrade.
    zip_path = updated.zip_path
    if not installed:
        await updated.download_archive()
        try:
            yield
        except ExtensionPreflightError:
            zip_path.unlink(missing_ok=True)
            raise
        return

    with TemporaryDirectory(dir=zip_path.parent) as backup_dir:
        downloaded = Path(backup_dir, "update.zip")
        await updated.download_archive(archive_path=downloaded)
        backup = Path(backup_dir, "installed.zip")
        if zip_path.is_file():
            zip_path.replace(backup)
        try:
            downloaded.replace(zip_path)
            yield
        except (Exception, asyncio.CancelledError):
            zip_path.unlink(missing_ok=True)
            if backup.is_file():
                backup.replace(zip_path)
            raise


def _preflight_install(
    ext: InstallableExtension,
    grants: list[ExtensionPermission] | None,
    skip_download: bool | None,
    allow_admin_policy_overrides: bool,
) -> bool:
    """Validate the staged release and report whether it is WASM."""
    try:
        config = ext.load_archive_config()
        ext.validate_archive(config)
        if ext.meta and ext.meta.installed_release:
            release = ext.meta.installed_release
            release.admin_only = release.admin_only or config.get("admin_only", False)
        ext.permissions = _validate_install_permissions(
            ext,
            grants,
            config,
            allow_admin_policy_overrides=allow_admin_policy_overrides,
        )
    except ValueError as exc:
        if skip_download:
            raise
        raise ExtensionPreflightError(str(exc)) from exc
    return config.get("extension_type") == "wasm"


def _validate_install_permissions(
    ext: InstallableExtension,
    grants: list[ExtensionPermission] | None,
    config: dict[str, Any],
    *,
    allow_admin_policy_overrides: bool = False,
) -> list[ExtensionPermission]:
    if config.get("extension_type") != "wasm":
        return []
    candidate = parse_wasm_extension_config(ext.id, config)
    permissions = validate_wasm_extension_permissions(
        ext,
        grants,
        candidate,
        allow_admin_policy_overrides=allow_admin_policy_overrides,
    )
    settings.validate_extension_redirects(
        ext.id, candidate.extension_redirects(permissions)
    )
    return permissions


def _validate_extension_update(ext: InstallableExtension) -> list[ExtensionPermission]:
    config = ext.load_archive_config()
    if not ExtensionConfig.model_validate(config).is_version_compatible():
        raise ValueError("Incompatible extension version")
    ext.validate_archive(config)
    if config.get("extension_type") != "wasm":
        return []

    requested = ExtensionPermission.list_from_config(config)
    granted = {permission.id: permission for permission in ext.permissions}
    if any(
        permission.id not in granted
        or permission.policies != granted[permission.id].policies
        or permission.allow_any_https != granted[permission.id].allow_any_https
        for permission in requested
    ):
        logger.info(f"Skipping extension '{ext.id}': permission approval required.")
        raise ValueError("Extension update requires permission approval.")
    return _validate_install_permissions(ext, requested, config)


async def _install_extension_update(
    updated: InstallableExtension,
    permissions: list[ExtensionPermission],
    reload_active: bool,
) -> Extension:
    if reload_active and updated.active:
        await deactivate_extension(updated.id, preserve_address=True)
    # Migrations must import the updated code before activation reloads routes.
    clear_extension_module_cache(updated.module_name)
    return await install_extension(
        updated,
        skip_download=True,
        granted_permissions=permissions,
        stop_background_work=not reload_active,
    )


async def _extract_wasm_archive(
    ext_info: InstallableExtension, *, restore_handler: bool = False
) -> None:
    limits = resolve_wasm_runtime_limits(ext_info)
    cancelled = Event()
    replacing = Event()

    def prepare(extracted_dir: Path) -> None:
        if cancelled.is_set():
            raise asyncio.CancelledError
        warm_wasm_extension(load_wasm_extension(ext_info.id, extracted_dir), limits)
        # A cancelled compile must not replace the installed files.
        if cancelled.is_set():
            raise asyncio.CancelledError
        replacing.set()

    worker = asyncio.create_task(
        asyncio.to_thread(ext_info.extract_wasm_archive, prepare)
    )
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancelled.set()
        # Drain even after repeated cancellation, before callers restore archives
        # or retry. File replacement may already have started after preparation.
        while not worker.done():
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(worker)
        if not worker.cancelled():
            worker.exception()
        raise
    finally:
        # A manual upgrade leaves the old routes running until activation.
        # Only the staged files were touched if preparation never finished.
        if restore_handler and not replacing.is_set():
            await save_address_handler_state(ext_info.id, active=True)


def _release_wasm_invocation(invocation_id: str) -> WasmInvocationHandle | None:
    with _wasm_invocation_lock:
        handle = _wasm_invocation_handles.pop(invocation_id, None)
        if handle:
            notify_wasm_capacity_changed()
        return handle
