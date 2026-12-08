from unittest.mock import AsyncMock

import pytest
from anyio import to_thread
from anyio.from_thread import BlockingPortal
from fastapi import WebSocketDisconnect
from pytest_mock.plugin import MockerFixture

from lnbits.core.services.notifications import send_ws_payment_notification
from lnbits.core.services.websockets import websocket_manager

pytestmark = pytest.mark.usefixtures("anyio_backend")


def test_websocket_api_connects_and_updates(test_client):
    with test_client.websocket_connect("/api/v1/ws/demo-item") as websocket:
        response = test_client.post("/api/v1/ws/demo-item", params={"data": "hello"})
        assert response.status_code == 200
        assert response.json() == {"sent": True, "data": "hello"}
        assert websocket.receive_text() == "hello"

        response = test_client.get("/api/v1/ws/demo-item/world")
        assert response.status_code == 200
        assert response.json() == {"sent": True, "data": "world"}
        assert websocket.receive_text() == "world"


def test_websocket_api_reports_send_failures(test_client, mocker: MockerFixture):
    mocker.patch(
        "lnbits.core.views.websocket_api.websocket_manager.send",
        AsyncMock(side_effect=RuntimeError("boom")),
    )

    post_response = test_client.post("/api/v1/ws/demo-item", params={"data": "oops"})
    assert post_response.status_code == 200
    assert post_response.json() == {"sent": False, "data": "oops"}

    get_response = test_client.get("/api/v1/ws/demo-item/oops")
    assert get_response.status_code == 200
    assert get_response.json() == {"sent": False, "data": "oops"}


@pytest.fixture
async def run_socket_client(test_client, monkeypatch):
    # Use the app's event loop for both wallet authorization and notification delivery.
    async with BlockingPortal() as portal:
        monkeypatch.setattr(test_client, "portal", portal)
        yield to_thread.run_sync


@pytest.mark.anyio
async def test_payment_and_wallet_notification_channels(
    test_client, to_wallet, invoice, run_socket_client
):
    def check():
        with test_client.websocket_connect(
            f"/api/v1/payments/ws/{invoice.payment_hash}"
        ) as ws:
            ws.portal.call(
                websocket_manager.send, invoice.payment_hash, "public message"
            )
            with test_client.websocket_connect(
                f"/api/v1/ws/{invoice.payment_hash}"
            ) as legacy_ws:
                for status in ("pending", "success", "failed"):
                    payment = invoice.model_copy(update={"status": status})
                    ws.portal.call(send_ws_payment_notification, to_wallet, payment)
                    assert ws.receive_json() == {"status": status}
                    assert legacy_ws.receive_json() == {
                        "pending": status == "pending",
                        "status": status,
                    }

        with test_client.websocket_connect(
            f"/api/v1/wallet/ws/{to_wallet.id}", headers={"X-Api-Key": to_wallet.inkey}
        ) as ws:
            ws.portal.call(websocket_manager.send, to_wallet.id, "public message")
            ws.portal.call(send_ws_payment_notification, to_wallet, invoice)
            data = ws.receive_json()
            assert data["wallet_balance"] == to_wallet.balance
            assert data["payment"]["payment_hash"] == invoice.payment_hash

    await run_socket_client(check)


@pytest.mark.anyio
async def test_wallet_notification_access(
    test_client, from_wallet, to_wallet, user_headers_from, run_socket_client
):
    def check():
        path = f"/api/v1/wallet/ws/{from_wallet.id}"
        token = user_headers_from["Authorization"].split()[1]
        cookie = {"cookie": f"cookie_access_token={token}"}
        for headers in [
            {},
            {"X-Api-Key": to_wallet.inkey},
            {**cookie, "origin": "https://other.example"},
        ]:
            with (
                pytest.raises(WebSocketDisconnect) as error,
                test_client.websocket_connect(path, headers=headers),
            ):
                pytest.fail("Wallet stream accepted unauthorized credentials")
            assert error.value.code == 1008

        for headers in [
            {"X-Api-Key": from_wallet.adminkey},
            user_headers_from,
            {**cookie, "origin": "http://testserver"},
        ]:
            with test_client.websocket_connect(path, headers=headers):
                pass

    await run_socket_client(check)
