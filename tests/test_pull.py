from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from sc_crawler.cli import cli, supported_records, supported_vendors
from sc_crawler.tables import Vendor

runner = CliRunner()


def _pull(tmp_path, monkeypatch, *args, failing_inventory=None):
    """Pull hcloud with stubbed inventories; return the result and Sentry check-ins."""

    def fail(self):
        raise RuntimeError("vendor API error")

    for record in supported_records:
        name = f"inventory_{record}"
        stub = fail if name == failing_inventory else lambda self: None
        monkeypatch.setattr(Vendor, name, stub)
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.example.com/1")
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    vendor_args = []
    for vendor in supported_vendors:
        if vendor.vendor_id != "hcloud":
            vendor_args += ["--exclude-vendor", vendor.vendor_id]
    with (
        patch("sentry_sdk.crons.capture_checkin") as capture_checkin,
        patch("sentry_sdk.capture_exception"),
    ):
        result = runner.invoke(
            cli,
            ["pull", "--connection-string", connection_string, *vendor_args, *args],
        )
    return result, capture_checkin.call_args_list


def test_pull_full_run_checks_in_to_sentry_crons(tmp_path, monkeypatch):
    result, checkins = _pull(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    assert len(checkins) == 1
    assert checkins[0].kwargs["monitor_slug"] == "crawler-pull-hcloud"
    assert checkins[0].kwargs["status"] == "ok"


def test_pull_spot_run_does_not_check_in(tmp_path, monkeypatch):
    result, checkins = _pull(
        tmp_path, monkeypatch, "--include-records", "server_prices_spot"
    )
    assert result.exit_code == 0, result.output
    assert checkins == []


@pytest.mark.parametrize("stored_vendor", [False, True])
def test_pull_failed_vendor_does_not_check_in(tmp_path, monkeypatch, stored_vendor):
    if stored_vendor:
        _pull(tmp_path, monkeypatch, "--include-records", "server_prices_spot")
    result, checkins = _pull(
        tmp_path, monkeypatch, failing_inventory="inventory_servers"
    )
    # the only vendor failing makes the whole pull fail
    assert result.exit_code == 1, result.output
    assert checkins == []
