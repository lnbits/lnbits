from click.testing import CliRunner
from pytest_mock import MockerFixture

from lnbits.commands import lnbits_cli


def test_database_migrate_runs_from_sync_cli(mocker: MockerFixture):
    migrate = mocker.patch("lnbits.commands.migrate_databases")

    result = CliRunner().invoke(lnbits_cli, ["db", "migrate"])

    assert result.exit_code == 0, result.exception
    migrate.assert_awaited_once_with()
