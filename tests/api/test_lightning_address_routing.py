import asyncio

import pytest
from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient
from lnurl import LnurlErrorResponse

from lnbits.core.views.lnurl_api import lnurl_router
from lnbits.settings import RedirectPath
from tests.helpers import make_lnurl_pay_response


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("address", "callback"),
    [
        ("Alice", "https://paylinks.example/alice"),
        ("ALICE+Store", "https://paylinks.example/alice+Store"),
        ("alice+other", None),
        ("alice+", None),
        ("core+Shop", "https://example.com/api/v1/lnurl/wallet/core+Shop/cb"),
        ("missing", "https://example.com/api/v1/lnurl/wallet/missing/cb"),
        ("busy", None),
        ("busy+Shop", None),
        ("unavailable", None),
        ("malformed", None),
        ("slow+Shop", None),
    ],
)
async def test_extension_first_lightning_address_routing(
    settings, mocker, address, callback
):
    settings.lnbits_ln_address_mode = "extension_first"
    settings.lnbits_extensions_redirects = [
        RedirectPath(
            ext_id="lnurlp",
            from_path="/.well-known/lnurlp",
            redirect_to_path="/api/v1/well-known",
        )
    ]
    core_lookup = mocker.patch(
        "lnbits.core.services.lightning_address.get_wallet_id_by_ln_address",
        return_value="core-wallet",
    )
    if address == "slow+Shop":
        mocker.patch("lnbits.core.views.lnurl_api.EXTENSION_LOOKUP_TIMEOUT", 0.02)
    app = FastAPI()
    app.include_router(lnurl_router)

    @app.get("/lnurlp/api/v1/well-known/{username}")
    async def pay_link(username: str):
        if username in {"alice", "alice+Store"}:
            return make_lnurl_pay_response(
                callback=f"https://paylinks.example/{username}"
            )
        if username == "missing":
            return Response(status_code=404)
        if username == "busy":
            return LnurlErrorResponse(reason="Rate unavailable.")
        if username == "unavailable":
            return Response(status_code=503)
        if username == "malformed":
            return {"unexpected": True}
        if username == "slow+Shop":
            await asyncio.sleep(0.2)
            return make_lnurl_pay_response()
        return LnurlErrorResponse(reason="Lightning address not found.")

    async with AsyncClient(
        transport=ASGITransport(app), base_url="https://example.com"
    ) as client:
        response = await client.get(f"/.well-known/lnurlp/{address}")

    assert response.status_code == 200
    if callback is None:
        assert response.json()["status"] == "ERROR"
        core_lookup.assert_not_awaited()
    else:
        assert response.json()["callback"] == callback
