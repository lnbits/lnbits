import pytest
from click.testing import CliRunner
from pytest_mock import MockerFixture

from lnbits.commands import lnbits_cli
from lnbits.wallets.macaroon import load_macaroon


def test_database_migrate_runs_from_sync_cli(mocker: MockerFixture):
    migrate = mocker.patch("lnbits.commands.migrate_databases")

    result = CliRunner().invoke(lnbits_cli, ["db", "migrate"])

    assert result.exit_code == 0, result.exception
    migrate.assert_awaited_once_with()


# The hex text of the 64 bytes macaroon is a multiple of the AES block size.
@pytest.mark.parametrize("length", [64, 65])
def test_encrypted_macaroon_can_be_loaded(mocker: MockerFixture, length: int):
    macaroon = (b"\x02\x01\x03lnd" + b"\xff" * (length - 6)).hex()
    mocker.patch("lnbits.commands.getpass", side_effect=[macaroon, "key"])
    mocker.patch("lnbits.wallets.macaroon.macaroon.getpass", return_value="key")

    result = CliRunner().invoke(lnbits_cli, ["encrypt", "macaroon"])

    assert result.exit_code == 0, result.exception
    encrypted_macaroon = result.output.splitlines()[-1]
    assert load_macaroon(encrypted_macaroon=encrypted_macaroon) == macaroon
