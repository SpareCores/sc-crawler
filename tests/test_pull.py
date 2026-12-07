from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from sc_crawler.cli import cli, supported_records, supported_vendors
from sc_crawler.tables import Country, Vendor

runner = CliRunner()


def _api_error(self):
    raise RuntimeError("vendor API error")


def _flush_error(self):
    # conflicts with the country stored at the start of the pull
    self.session.add(Country(country_id="DE", continent="Europe"))
    self.session.flush()


def _pull(
    tmp_path, monkeypatch, *args, failing_inventory=None, environment="production"
):
    """Pull hcloud with stubbed inventories; return the result and Sentry mock."""
    for record in supported_records:
        name = f"inventory_{record}"
        if failing_inventory and name == failing_inventory[0]:
            monkeypatch.setattr(Vendor, name, failing_inventory[1])
        else:
            monkeypatch.setattr(Vendor, name, lambda self: None)
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.example.com/1")
    if environment:
        monkeypatch.setenv("SENTRY_ENVIRONMENT", environment)
    else:
        monkeypatch.delenv("SENTRY_ENVIRONMENT", raising=False)
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    vendor_args = []
    for vendor in supported_vendors:
        if vendor.vendor_id != "hcloud":
            vendor_args += ["--exclude-vendor", vendor.vendor_id]
    # sentry_sdk is an optional dependency
    sentry_sdk = MagicMock()
    with patch.dict(
        "sys.modules", {"sentry_sdk": sentry_sdk, "sentry_sdk.crons": sentry_sdk.crons}
    ):
        result = runner.invoke(
            cli,
            ["pull", "--connection-string", connection_string, *vendor_args, *args],
        )
    return result, sentry_sdk


def test_pull_full_run_checks_in_to_sentry_crons(tmp_path, monkeypatch):
    result, sentry_sdk = _pull(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    sentry_sdk.crons.capture_checkin.assert_called_once()
    kwargs = sentry_sdk.crons.capture_checkin.call_args.kwargs
    assert kwargs["monitor_slug"] == "crawler-pull-hcloud"
    assert kwargs["status"] == sentry_sdk.crons.MonitorStatus.OK


@pytest.mark.parametrize("environment", ["development", None])
def test_pull_non_production_run_does_not_check_in(tmp_path, monkeypatch, environment):
    result, sentry_sdk = _pull(tmp_path, monkeypatch, environment=environment)
    assert result.exit_code == 0, result.output
    sentry_sdk.crons.capture_checkin.assert_not_called()


def test_pull_spot_run_does_not_check_in(tmp_path, monkeypatch):
    result, sentry_sdk = _pull(
        tmp_path, monkeypatch, "--include-records", "server_prices_spot"
    )
    assert result.exit_code == 0, result.output
    sentry_sdk.crons.capture_checkin.assert_not_called()


@pytest.mark.filterwarnings("ignore:New instance:sqlalchemy.exc.SAWarning")
@pytest.mark.parametrize("error", [_api_error, _flush_error])
@pytest.mark.parametrize("stored_vendor", [False, True])
def test_pull_failed_vendor_does_not_check_in(
    tmp_path, monkeypatch, stored_vendor, error
):
    if stored_vendor:
        _pull(tmp_path, monkeypatch, "--include-records", "server_prices_spot")
    result, sentry_sdk = _pull(
        tmp_path, monkeypatch, failing_inventory=("inventory_servers", error)
    )
    # the only vendor failing makes the whole pull fail
    assert isinstance(result.exception, RuntimeError), result.output
    assert "All vendors failed" in str(result.exception)
    sentry_sdk.crons.capture_checkin.assert_not_called()
