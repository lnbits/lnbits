"""One-shot NIP-01 publication for WASM guests."""

import asyncio
import json
import logging
import time
from collections import deque
from typing import Literal
from urllib.parse import urlsplit

import httpx
import nostr_sdk as sdk
from websockets.asyncio.client import ClientConnection

from lnbits.helpers import is_public_host
from lnbits.settings import settings
from lnbits.utils.safe_http import safe_websocket

MAX_EVENT_BYTES = 64 * 1024
MAX_RELAYS = 10
PUBLISH_TIMEOUT = 5.0
EXTENSION_LIMIT = 60
USER_LIMIT = 12

RelayStatus = Literal["accepted", "rejected", "timeout", "error"]

# websockets can log frame contents and handshake headers at debug level.
_socket_logger = logging.Logger(__name__)
_socket_logger.disabled = True
_slots = asyncio.Semaphore(16)
_publications: dict[str, deque[float]] = {}


async def publish_event(
    extension_id: str,
    owner_id: str | None,
    event_json: str,
    relays: list[str],
    execution_deadline: float | None,
) -> tuple[str, dict[str, RelayStatus]]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PUBLISH_TIMEOUT
    if execution_deadline is not None:
        # Leave time for the guest to return partial results before Wasmtime stops.
        remaining = execution_deadline - time.monotonic() - 0.1
        deadline = min(deadline, loop.time() + remaining)

    event_id, frame = _event_frame(event_json)
    targets = _relay_urls(relays)
    _check_rate(extension_id, owner_id)
    slots = asyncio.Semaphore(4)
    async with asyncio.TaskGroup() as group:
        tasks = {
            url: group.create_task(_publish(url, event_id, frame, slots, deadline))
            for url in targets
        }
    return event_id, {url: task.result() for url, task in tasks.items()}


def _event_frame(payload: str) -> tuple[str, str]:
    if len(payload.encode()) > MAX_EVENT_BYTES:
        raise ValueError("Nostr event exceeds 64 KiB.")
    try:
        # The SDK ignores unknown fields. Reject them, including key material,
        # and serialize only the verified SDK event into the outbound frame.
        data = json.loads(payload)
        if not isinstance(data, dict) or data.keys() != {
            "id",
            "pubkey",
            "created_at",
            "kind",
            "tags",
            "content",
            "sig",
        }:
            raise ValueError
        event = sdk.Event.from_json(payload)
        if not event.verify():
            raise ValueError
        encoded = event.as_json()
        if len(encoded.encode()) > MAX_EVENT_BYTES:
            raise ValueError
        return event.id().to_hex(), f'["EVENT",{encoded}]'
    except (sdk.NostrSdkError.Generic, ValueError, RecursionError):
        raise ValueError("Invalid signed Nostr event.") from None


def _relay_urls(relays: list[str]) -> list[str]:
    targets: dict[tuple[bytes, bytes], str] = {}
    for relay in relays:
        try:
            if len(relay) > 2048:
                raise ValueError
            url = httpx.URL(relay)
            if (
                url.scheme != "wss"
                or url.port == 0
                or url.userinfo
                or urlsplit(relay).username is not None
                or "#" in relay
                or not is_public_host(url.raw_host.decode("ascii"))
            ):
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            raise ValueError("Expected a public wss:// Nostr relay URL.") from None
        targets.setdefault((url.netloc, url.raw_path), str(url))
        if len(targets) > MAX_RELAYS:
            raise ValueError("At most 10 unique Nostr relays are allowed.")
    return list(targets.values())


def _check_rate(extension_id: str, owner_id: str | None) -> None:
    # All checks and reservations run together on the host event loop. Owner
    # hashes are shared by user routes, schedules and invoice-paid events.
    now = time.monotonic()
    for key, times in list(_publications.items()):
        while times and now - times[0] >= 60:
            times.popleft()
        if not times:
            del _publications[key]
    limits = {f"extension:{extension_id}": EXTENSION_LIMIT}
    if owner_id:
        limits[f"user:{owner_id}"] = USER_LIMIT
    if any(len(_publications.get(key, ())) >= limit for key, limit in limits.items()):
        raise PermissionError("Nostr publication rate limit exceeded.")
    for key in limits:
        _publications.setdefault(key, deque()).append(now)


async def _publish(
    url: str, event_id: str, frame: str, slots: asyncio.Semaphore, deadline: float
) -> RelayStatus:
    decision: RelayStatus | None = None
    try:
        async with asyncio.timeout_at(deadline), slots, _slots:
            if asyncio.get_running_loop().time() >= deadline:
                return "timeout"
            async with safe_websocket(
                url,
                apply_callback_rules=False,
                max_size=4096,
                logger=_socket_logger,
                abort_on_cancel=True,
            ) as socket:
                if not settings.lnbits_running:
                    return "error"
                await socket.send(frame)
                decision = await _acknowledgement(socket, event_id)
    except TimeoutError:
        # Keep a confirmed result if the peer stalls during the closing handshake.
        return decision or "timeout"
    except Exception:
        # Never pass DNS, TLS, handshake, or peer-controlled details to the guest.
        return decision or "error"
    return decision or "error"


async def _acknowledgement(socket: ClientConnection, event_id: str) -> RelayStatus:
    # A relay may send a NOTICE or AUTH challenge before its OK.
    for _ in range(8):
        raw = await socket.recv()
        if not isinstance(raw, str):
            return "error"
        message = json.loads(raw)
        if not isinstance(message, list) or not message:
            return "error"
        if message[0] != "OK":
            continue
        if (
            len(message) != 4
            or message[1] != event_id
            or not isinstance(message[2], bool)
            or not isinstance(message[3], str)
        ):
            return "error"
        return "accepted" if message[2] else "rejected"
    return "error"
