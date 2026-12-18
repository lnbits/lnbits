"""Directed messages sent with the instance's configured providers."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import nostr_sdk as sdk
from pydantic import BaseModel, ConfigDict, Field, field_validator

from lnbits.helpers import is_valid_email_address
from lnbits.settings import settings

from ..client.nostr import publish_event
from .registry import extension_api_method

if TYPE_CHECKING:
    from .host import ExtensionHostAPI

_SEND_TIMEOUT = 5.0
_recent: deque[tuple[float, str, str, int]] = deque()


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    message: str = Field(min_length=1, max_length=4096, pattern=r"\S")


class SendEmailRequest(MessageRequest):
    to: list[str] = Field(min_length=1, max_length=10)
    subject: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")

    @field_validator("to")
    @classmethod
    def validate_recipients(cls, addresses: list[str]) -> list[str]:
        if any(len(a) > 254 or not is_valid_email_address(a) for a in addresses):
            raise ValueError("Invalid email address.")
        if len(set(addresses)) != len(addresses):
            raise ValueError("Duplicate email address.")
        return addresses


class SendNostrDmRequest(MessageRequest):
    npub: str = Field(pattern=r"^npub1[a-z0-9]{58}$")

    @field_validator("npub")
    @classmethod
    def validate_npub(cls, npub: str) -> str:
        try:
            sdk.PublicKey.parse(npub)
        except sdk.NostrSdkError.Generic:
            raise ValueError("Invalid npub.") from None
        return npub


class SendTelegramMessageRequest(MessageRequest):
    chat_id: str = Field(pattern=r"^(-?[1-9][0-9]{0,18}|@[a-zA-Z][a-zA-Z0-9_]{4,31})$")


class SendMessageResponse(BaseModel):
    success: bool
    error: str | None = None


class ExtensionMessagingAPI:
    def __init__(self, api: ExtensionHostAPI) -> None:
        self.api = api

    @extension_api_method(
        method_id="messaging.send_email",
        namespace="messaging",
        name="Send email",
        host_interface="messaging",
        host_name="send_email",
        sdk_name="sendEmail",
        description="Send plain text to explicit recipients using the server mailer.",
        required_permission="messaging.send_email",
    )
    async def send_email(self, request: SendEmailRequest) -> SendMessageResponse:
        from lnbits.core.services.notifications import send_email

        return await self._send(
            settings.is_email_notifications_configured(),
            lambda: send_email(
                settings.lnbits_email_notifications_server,
                settings.lnbits_email_notifications_port,
                settings.lnbits_email_notifications_username,
                settings.lnbits_email_notifications_password,
                settings.lnbits_email_notifications_email,
                request.to,
                request.subject,
                request.message,
                hide_recipients=True,
                timeout=_SEND_TIMEOUT,
            ),
            recipients=len(request.to),
        )

    @extension_api_method(
        method_id="messaging.send_nostr_dm",
        namespace="messaging",
        name="Send Nostr direct message",
        host_interface="messaging",
        host_name="send_nostr_dm",
        sdk_name="sendNostrDm",
        description="Send an encrypted DM to an npub using the server key and relays.",
        required_permission="messaging.send_nostr_dm",
    )
    async def send_nostr_dm(self, request: SendNostrDmRequest) -> SendMessageResponse:
        return await self._send(
            settings.lnbits_nostr_notifications_enabled
            and bool(settings.lnbits_nostr_notifications_private_key)
            and bool(settings.lnbits_nostr_messaging_relays),
            lambda: self._send_dm(request),
            provider_manages_timeout=True,
        )

    @extension_api_method(
        method_id="messaging.send_telegram_message",
        namespace="messaging",
        name="Send Telegram message",
        host_interface="messaging",
        host_name="send_telegram_message",
        sdk_name="sendTelegramMessage",
        description="Send plain text to a chat using the server Telegram bot.",
        required_permission="messaging.send_telegram_message",
    )
    async def send_telegram_message(
        self, request: SendTelegramMessageRequest
    ) -> SendMessageResponse:
        from lnbits.core.services.notifications import send_telegram_message

        async def deliver() -> bool:
            result = await send_telegram_message(
                settings.lnbits_telegram_notifications_access_token,
                request.chat_id,
                request.message,
                markdown=False,
            )
            return result.get("ok") is True

        return await self._send(
            settings.lnbits_telegram_notifications_enabled
            and bool(settings.lnbits_telegram_notifications_access_token),
            deliver,
        )

    async def _send(
        self,
        configured: bool,
        deliver: Callable[[], Awaitable[bool]],
        recipients: int = 1,
        *,
        provider_manages_timeout: bool = False,
    ) -> SendMessageResponse:
        from lnbits.core.services.extensions import cancellable_wasm_host_call

        api = self.api
        with cancellable_wasm_host_call(api.invocation_id) as invocation:
            if not api.owner_id or not (
                (api.context == "user" and api.user_id)
                or api.is_invoice_paid_event(invocation)
            ):
                raise PermissionError("Messaging is unavailable in this context.")
            if not configured:
                return SendMessageResponse(success=False, error="not_configured")
            _reserve(api.extension_id, api.owner_id, recipients)
            timeout = _SEND_TIMEOUT
            if api.storage.execution_deadline is not None:
                timeout = min(
                    timeout, api.storage.execution_deadline - time.monotonic() - 0.1
                )
            if timeout <= 0:
                return SendMessageResponse(success=False, error="timeout")
            try:
                # The Nostr publisher needs to collect acknowledgements after
                # timing out individual relays at the invocation deadline.
                async with asyncio.timeout(
                    None if provider_manages_timeout else timeout
                ):
                    success = await deliver()
            except TimeoutError:
                return SendMessageResponse(success=False, error="timeout")
            except Exception:
                # Provider errors can contain credentials, addresses and message text.
                success = False
            return SendMessageResponse(
                success=success, error=None if success else "send_failed"
            )

    async def _send_dm(self, request: SendNostrDmRequest) -> bool:
        keys = sdk.Keys.parse(settings.lnbits_nostr_notifications_private_key)
        signer = sdk.NostrSigner.keys(keys)
        recipient = sdk.PublicKey.parse(request.npub)
        if settings.lnbits_nostr_notifications_protocol == "nip17":
            rumor = sdk.EventBuilder.private_msg_rumor(
                recipient, request.message
            ).build(keys.public_key())
            event = await sdk.gift_wrap(signer, recipient, rumor)
        else:
            encrypted = await signer.nip04_encrypt(recipient, request.message)
            event = (
                sdk.EventBuilder(sdk.Kind(4), encrypted)
                .tags([sdk.Tag.public_key(recipient)])
                .sign_with_keys(keys)
            )
        _, statuses = await publish_event(
            self.api.extension_id,
            self.api.owner_id,
            event.as_json(),
            settings.lnbits_nostr_messaging_relays,
            self.api.storage.execution_deadline,
        )
        if "accepted" in statuses.values():
            return True
        if "timeout" in statuses.values():
            raise TimeoutError
        return False


def _reserve(extension: str, owner: str, count: int) -> None:
    # Reserve the whole batch before yielding to the provider. The same owner
    # hash follows the user across extensions, routes and invoice events.
    now = time.monotonic()
    while _recent and now - _recent[0][0] >= 60:
        _recent.popleft()
    by_extension = sum(n for _, ext, _, n in _recent if ext == extension)
    by_owner = sum(n for _, _, user, n in _recent if user == owner)
    if by_extension + count > 60 or by_owner + count > 12:
        raise PermissionError("Messaging rate limit exceeded.")
    _recent.append((now, extension, owner, count))
