import asyncio
import json
from collections import deque
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import nostr_sdk as sdk
import pytest

from lnbits.core.models.extensions import ExtensionPermission, WasmInvocation
from lnbits.core.services import extensions, notifications
from lnbits.core.wasm_ext.api import ExtensionAPIHost, ExtensionHostAPI, messaging
from lnbits.core.wasm_ext.api.permissions import validate_wasm_extension_permissions
from lnbits.core.wasm_ext.api.registry import get_extension_api_method
from lnbits.core.wasm_ext.client import nostr
from lnbits.helpers import sha256s
from tests.helpers import make_installable_extension
from tests.unit.test_wasm_extension_permissions import _wasm_config

pytestmark = pytest.mark.anyio
EMAIL = "messaging.send_email"
DM = "messaging.send_nostr_dm"
TELEGRAM = "messaging.send_telegram_message"
MAIL = {"to": ["buyer@example.com"], "subject": "Order", "message": "Received"}
CHAT = {"chatId": "-10012345", "message": "New order"}
PAYLOADS = {
    EMAIL: MAIL,
    DM: {"npub": sdk.Keys.generate().public_key().to_bech32(), "message": "Shipped"},
    TELEGRAM: CHAT,
}
OK = {"success": True, "error": None}
FAILED = {"success": False, "error": "send_failed"}


def host(
    user: str | None = "alice",
    context="user",
    extension="demo",
    grants=tuple(PAYLOADS),
    **kw,
):
    return ExtensionAPIHost(
        ExtensionHostAPI(extension, grants, user_id=user, context=context, **kw)
    )


@pytest.fixture(autouse=True)
def reset_limits(monkeypatch):
    monkeypatch.setattr(messaging, "_recent", deque())


@pytest.fixture
def telegram(settings, monkeypatch):
    monkeypatch.setattr(settings, "lnbits_telegram_notifications_enabled", True)
    monkeypatch.setattr(settings, "lnbits_telegram_notifications_access_token", "bot")
    send = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(notifications, "send_telegram_message", send)
    return send


def test_permissions_and_sdk():
    ext = make_installable_extension("demo")
    config = _wasm_config(ext.id, [{"id": name} for name in PAYLOADS])
    with pytest.raises(ValueError, match="requires permission approval"):
        validate_wasm_extension_permissions(ext, None, config)
    for name in PAYLOADS:
        method = get_extension_api_method(name)
        assert method.require_auth and method.required_permission == name
        grant = ExtensionPermission(id=name)
        assert validate_wasm_extension_permissions(ext, [grant], config) == [grant]

    generate = run_path(
        str(Path(__file__).parents[2] / "tools/codegen/extension_sdk_typescript.py")
    )["generate_typescript_sdk"]
    types = generate(method_ids=list(PAYLOADS))
    for fn in ["sendEmail", "sendNostrDm", "sendTelegramMessage"]:
        assert f"return host.messaging.{fn}(input)" in types
    assert "to: string[]" in types and "chatId: string" in types
    assert "success: boolean" in types and "privateKey" not in types


@pytest.mark.parametrize("method", PAYLOADS)
async def test_independent_permissions_and_disabled_provider(
    method, settings, monkeypatch
):
    grants = [name for name in PAYLOADS if name != method]
    grants += ["notifications.send_user_notification", "nostr.publish"]
    with pytest.raises(PermissionError, match=method):
        await host(grants=grants).invoke(method, PAYLOADS[method])
    for channel in ["email", "nostr", "telegram"]:
        monkeypatch.setattr(settings, f"lnbits_{channel}_notifications_enabled", False)
    assert await host().invoke(method, PAYLOADS[method]) == {
        "success": False,
        "error": "not_configured",
    }


@pytest.mark.parametrize(
    "context,user",
    [
        ("public", None),
        ("event", None),
        ("admin", None),
        ("schedule", "alice"),
        ("schedule", None),
        ("websocket", "alice"),
        ("websocket-handshake", None),
    ],
)
async def test_disallowed_contexts(telegram, context, user):
    api = host(user, context, owner_id=sha256s("alice"))
    with pytest.raises(PermissionError):
        await api.invoke(TELEGRAM, CHAT)
    telegram.assert_not_awaited()


async def test_bound_invoice_event_only(telegram, monkeypatch):
    invoice = WasmInvocation(
        id="event",
        extension_id="demo",
        export_name="paid",
        trigger_type="event",
        event_type="invoice_paid",
        wallet_id="wallet",
        user_id=sha256s("alice"),
    )
    monkeypatch.setitem(
        extensions._wasm_invocation_handles,
        invoice.id,
        extensions.WasmInvocationHandle(invoice),
    )
    api = host(None, "event", owner_id=invoice.user_id, invocation_id=invoice.id)
    assert await api.invoke(TELEGRAM, CHAT) == OK
    for field in ("trigger_type", "event_type", "wallet_id", "user_id", "extension_id"):
        original = getattr(invoice, field)
        setattr(invoice, field, "" if field == "wallet_id" else "other")
        with pytest.raises(PermissionError):
            await api.invoke(TELEGRAM, CHAT)
        setattr(invoice, field, original)
    telegram.assert_awaited_once_with(
        "bot", CHAT["chatId"], CHAT["message"], markdown=False
    )


@pytest.mark.parametrize(
    "method,fields",
    [
        (EMAIL, {"to": []}),
        (EMAIL, {"to": ["a@example.com"] * 2}),
        (EMAIL, {"to": [f"{i}@example.com" for i in range(11)]}),
        (EMAIL, {"to": ["a@example.com\nBcc: other@example.com"]}),
        (EMAIL, {"subject": "Order\r\nBcc: other@example.com"}),
        (EMAIL, {"from": "other@example.com"}),
        (DM, {"npub": "npub1" + "0" * 58}),
        (DM, {"relays": ["wss://other.example"]}),
        (DM, {"privateKey": "secret"}),
        (TELEGRAM, {"chatId": " "}),
        (TELEGRAM, {"message": "  "}),
        (TELEGRAM, {"message": "x" * 4097}),
        (TELEGRAM, {"token": "secret"}),
    ],
)
async def test_validation_does_not_disclose_inputs(method, fields):
    with pytest.raises(ValueError, match=r"^Invalid messaging request\.$"):
        await host().invoke(method, {**PAYLOADS[method], **fields})


async def test_email_hides_recipients_and_detects_refusals(settings, monkeypatch):
    monkeypatch.setattr(settings, "lnbits_email_notifications_enabled", True)
    monkeypatch.setattr(
        settings, "lnbits_email_notifications_email", "shop@example.com"
    )
    smtp = MagicMock()
    monkeypatch.setattr(notifications.smtplib, "SMTP", smtp)
    server = smtp.return_value.__enter__.return_value
    server.sendmail.return_value = {}
    to = ["one@example.com", "two@example.com"]
    send = host().import_object()["lnbits:extension/messaging"]["sendEmail"]
    assert await send({**MAIL, "to": to}) == OK
    sender, envelope, body = server.sendmail.call_args.args
    assert sender == "shop@example.com" and envelope == to
    assert "Subject: Order" in body and "Received" in body
    assert all(email not in body for email in to)
    server.sendmail.return_value = {to[1]: (550, "rejected")}
    assert await send({**MAIL, "to": to}) == FAILED
    server.login.side_effect = OSError("private SMTP response")
    assert await send(MAIL) == FAILED


@pytest.mark.parametrize("protocol", ["nip17", "nip04"])
async def test_encrypted_dm_requires_relay_acceptance(protocol, settings, monkeypatch):
    sender, recipient = sdk.Keys.generate(), sdk.Keys.generate()
    relay = "wss://relay.example"
    monkeypatch.setattr(settings, "lnbits_nostr_notifications_enabled", True)
    monkeypatch.setattr(settings, "lnbits_nostr_notifications_protocol", protocol)
    monkeypatch.setattr(
        settings,
        "lnbits_nostr_notifications_private_key",
        sender.secret_key().to_bech32(),
    )
    monkeypatch.setattr(settings, "lnbits_nostr_messaging_relays", [])
    publish = AsyncMock(return_value=("id", {relay: "accepted"}))
    monkeypatch.setattr(messaging, "publish_event", publish)
    request = {"npub": recipient.public_key().to_bech32(), "message": "Shipped"}
    assert (await host().invoke(DM, request))["error"] == "not_configured"
    publish.assert_not_awaited()
    monkeypatch.setattr(settings, "lnbits_nostr_messaging_relays", [relay])
    assert await host().invoke(DM, request) == OK
    assert publish.await_args
    ext, owner, payload, targets, _ = publish.await_args.args
    assert (ext, owner, targets) == ("demo", sha256s("alice"), [relay])
    event = sdk.Event.from_json(payload)
    assert event.verify() and request["message"] not in payload
    signer = sdk.NostrSigner.keys(recipient)
    if protocol == "nip17":
        opened = await sdk.UnwrappedGift.from_gift_wrap(signer, event)
        assert opened.sender().to_hex() == sender.public_key().to_hex()
        assert opened.rumor().content() == request["message"]
    else:
        assert event.kind().as_u16() == 4
        assert event.author().to_hex() == sender.public_key().to_hex()
        assert (
            await signer.nip04_decrypt(event.author(), event.content())
            == request["message"]
        )
    publish.return_value = ("id", {relay: "rejected"})
    assert await host().invoke(DM, request) == FAILED


@pytest.mark.parametrize("accepted", [True, False])
async def test_dm_with_one_stalled_relay(accepted, settings, monkeypatch):
    fast, slow = "wss://fast.example", "wss://slow.example"
    monkeypatch.setattr(settings, "lnbits_running", True)
    monkeypatch.setattr(settings, "lnbits_nostr_notifications_enabled", True)
    monkeypatch.setattr(
        settings,
        "lnbits_nostr_notifications_private_key",
        sdk.Keys.generate().secret_key().to_bech32(),
    )
    monkeypatch.setattr(settings, "lnbits_nostr_messaging_relays", [fast, slow])
    monkeypatch.setattr(nostr, "_publications", {})
    connections = {fast: AsyncMock(), slow: AsyncMock()}
    monkeypatch.setattr(nostr, "safe_websocket", lambda url, **kw: connections[url])
    responding = connections[fast].__aenter__.return_value
    stalled = connections[slow].__aenter__.return_value

    async def acknowledge(frame):
        event = json.loads(frame)[1]
        responding.recv.return_value = json.dumps(["OK", event["id"], accepted, ""])

    responding.send.side_effect = acknowledge
    stalled.recv.side_effect = asyncio.Event().wait
    api = host(runtime_limits={"wasm_runtime_max_execution_ms": 300})
    async with asyncio.timeout(2):
        result = await api.invoke(DM, PAYLOADS[DM])
    responding.recv.assert_awaited_once()
    stalled.recv.assert_awaited_once()
    assert result == (OK if accepted else {"success": False, "error": "timeout"})


async def test_telegram_failure_and_timeout_are_sanitized(telegram, monkeypatch):
    telegram.return_value = {"ok": False, "description": "private"}
    assert await host().invoke(TELEGRAM, CHAT) == FAILED
    telegram.side_effect = RuntimeError("secret token")
    assert await host().invoke(TELEGRAM, CHAT) == FAILED

    async def stalled(*args, **kwargs):
        await asyncio.sleep(10)

    telegram.side_effect = stalled
    monkeypatch.setattr(messaging, "_SEND_TIMEOUT", 0.01)
    assert (await host().invoke(TELEGRAM, CHAT))["error"] == "timeout"


async def test_recipient_limits_across_channels_and_extensions(
    telegram, settings, monkeypatch
):
    monkeypatch.setattr(settings, "lnbits_email_notifications_enabled", True)
    monkeypatch.setattr(
        settings, "lnbits_email_notifications_email", "shop@example.com"
    )
    monkeypatch.setattr(notifications, "send_email", AsyncMock(return_value=True))
    now = 0
    monkeypatch.setattr(messaging, "time", SimpleNamespace(monotonic=lambda: now))
    batch = {**MAIL, "to": [f"{i}@example.com" for i in range(10)]}
    for user in ["alice", "bob", "cat", "dan", "eli", "flo"]:
        assert await host(user).invoke(EMAIL, batch) == OK
    with pytest.raises(PermissionError, match="rate limit"):
        await host("other").invoke(TELEGRAM, CHAT)
    other = host(extension="other")
    assert await other.invoke(TELEGRAM, CHAT) == OK
    assert await other.invoke(TELEGRAM, CHAT) == OK
    with pytest.raises(PermissionError, match="rate limit"):
        await other.invoke(TELEGRAM, CHAT)
    now = 60
    assert await host().invoke(TELEGRAM, CHAT) == OK
    assert telegram.await_count == 3
