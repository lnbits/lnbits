import json

import httpx
import pytest

from lnbits.wallets.clnrest import CLNRestWallet


@pytest.fixture
async def clnrest_invoice_backend(monkeypatch, settings):
    requests = []

    def handler(request):
        assert request.url.path == "/v1/invoice"
        requests.append(json.loads(request.content))
        return httpx.Response(
            200, json={"payment_hash": "00" * 32, "bolt11": "lnbc1test"}
        )

    settings.clnrest_url = "http://localhost:3010"
    settings.clnrest_readonly_rune = "read"
    settings.clnrest_invoice_rune = "invoice"
    async with httpx.AsyncClient(
        base_url=settings.clnrest_url, transport=httpx.MockTransport(handler)
    ) as client:
        monkeypatch.setattr(CLNRestWallet, "_create_client", lambda self: client)
        yield CLNRestWallet(), requests


@pytest.mark.anyio
async def test_clnrest_unhashed_description_requests_description_hash(
    clnrest_invoice_backend,
):
    wallet, requests = clnrest_invoice_backend
    metadata = '[["text/plain", "Payment to alice"]]'

    response = await wallet.create_invoice(
        1, memo="ignored", unhashed_description=metadata.encode()
    )

    assert response.ok
    assert requests[0]["description"] == metadata
    assert requests[0]["deschashonly"] is True


@pytest.mark.anyio
async def test_clnrest_memo_keeps_plain_description(clnrest_invoice_backend):
    wallet, requests = clnrest_invoice_backend

    response = await wallet.create_invoice(1, memo="coffee")

    assert response.ok
    assert requests[0]["description"] == "coffee"
    assert "deschashonly" not in requests[0]
