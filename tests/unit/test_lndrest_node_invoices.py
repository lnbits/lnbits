import pytest
from pytest_mock.plugin import MockerFixture

from lnbits.db import Filters
from lnbits.nodes.lndrest import LndRestNode
from lnbits.utils.cache import Cache


@pytest.mark.anyio
@pytest.mark.parametrize(
    "state, pending",
    [
        ("OPEN", True),
        ("ACCEPTED", True),
        ("PENDING_SETTLE", True),
        ("CANCELED", True),
        ("SETTLED", False),
    ],
)
async def test_only_settled_lnd_invoices_show_as_received(
    mocker: MockerFixture, state, pending
):
    node = LndRestNode(mocker.Mock())
    mocker.patch("lnbits.nodes.lndrest.cache", Cache())
    invoice = {
        "state": state,
        "r_hash": "AQ==",
        "r_preimage": "",
        "value_msat": "1000",
        "memo": "test",
        "creation_date": "1700000000",
        "settle_date": "1700000010" if state == "SETTLED" else "0",
        "expiry": "3600",
        "payment_request": "lnbc1test",
    }
    response = {"invoices": [invoice], "last_index_offset": "1"}
    mocker.patch.object(node, "get", mocker.AsyncMock(return_value=response))

    page = await node.get_invoices(Filters(limit=1))

    assert page.data[0].pending is pending
