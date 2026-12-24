import sqlite3
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, create_engine, select
from typer.testing import CliRunner

from sc_crawler.cli import cli, supported_vendors
from sc_crawler.parallel import BatchedProgress, scratch_session
from sc_crawler.table_fields import Status
from sc_crawler.tables import Region, Vendor, VendorComplianceLink, tables
from sc_crawler.vendors import gcp, hcloud

runner = CliRunner()


def _region(vendor_id, region_id):
    return Region(
        vendor_id=vendor_id,
        region_id=region_id,
        name=region_id,
        api_reference=region_id,
        display_name=region_id,
        country_id="DE",
    )


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / "db.sqlite")
    engine = create_engine(f"sqlite:///{path}")
    for table in tables:
        table.__table__.create(engine)
    with Session(engine) as session:
        session.merge(hcloud)
        session.merge(gcp)
        session.add_all([_region("hcloud", "nbg1"), _region("gcp", "europe-west1")])
        session.commit()
    return path


def _regions(database):
    with Session(create_engine(f"sqlite:///{database}")) as session:
        return {
            (r.vendor_id, r.region_id): r.status for r in session.exec(select(Region))
        }


def test_scratch_sessions_write_in_parallel(database, tmp_path):
    """Open transactions of two vendors would lock each other out of a shared file."""
    with (
        scratch_session(database, tmp_path, "hcloud", tables) as hcloud_session,
        scratch_session(database, tmp_path, "gcp", tables) as gcp_session,
    ):
        # only the rows of the vendor are loaded
        assert [r.region_id for r in hcloud_session.exec(select(Region))] == ["nbg1"]
        hcloud_session.exec(select(Region)).one().status = Status.INACTIVE
        hcloud_session.add(_region("hcloud", "fsn1"))
        hcloud_session.flush()
        gcp_session.add(_region("gcp", "europe-west3"))
        gcp_session.flush()
        # nothing is written, and the database is not locked until the end
        assert len(_regions(database)) == 2
        with sqlite3.connect(database, timeout=0) as connection:
            connection.execute("BEGIN IMMEDIATE")
        hcloud_session.commit()
        gcp_session.commit()
    assert _regions(database) == {
        ("hcloud", "nbg1"): Status.INACTIVE,
        ("hcloud", "fsn1"): Status.ACTIVE,
        ("gcp", "europe-west1"): Status.ACTIVE,
        ("gcp", "europe-west3"): Status.ACTIVE,
    }


def test_scratch_session_is_dropped_on_error(database, tmp_path):
    before = _regions(database)
    with pytest.raises(RuntimeError, match="vendor API error"):
        with scratch_session(database, tmp_path, "hcloud", tables) as session:
            session.add(_region("hcloud", "fsn1"))
            session.commit()
            raise RuntimeError("vendor API error")
    assert _regions(database) == before


def test_batched_progress_sends_all_advances_in_a_few_updates():
    proxy = MagicMock()
    progress = BatchedProgress(proxy)
    for _ in range(1000):
        progress.update(1, advance=1)
    progress.update(1, visible=False)
    calls = [call.kwargs for call in proxy.update.call_args_list]
    assert sum(call["advance"] for call in calls) == 1000
    assert calls[-1]["visible"] is False
    assert len(calls) < 100


def _pull(monkeypatch, connection_string, *args):
    monkeypatch.setattr("sc_crawler.cli.inspector_task_images", lambda: {})
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    return runner.invoke(cli, ["pull", "--connection-string", connection_string, *args])


def test_pull_jobs_matches_the_sequential_pull(tmp_path, monkeypatch):
    # static data, so no need for credentials
    args = ["--include-records", "compliance_frameworks", "--jobs"]
    links = {}
    for jobs in ["1", "3"]:
        connection_string = f"sqlite:///{tmp_path / jobs}.sqlite"
        result = _pull(monkeypatch, connection_string, *args, jobs)
        assert result.exit_code == 0, result.output
        with Session(create_engine(connection_string)) as session:
            vendors = session.exec(select(Vendor.vendor_id, Vendor.status)).all()
            assert sorted(vendors) == sorted(
                (v.vendor_id, Status.ACTIVE) for v in supported_vendors
            )
            links[jobs] = {
                (link.vendor_id, link.compliance_framework_id, link.status)
                for link in session.exec(select(VendorComplianceLink))
            }
    assert links["1"]
    assert links["1"] == links["3"]


def test_pull_jobs_keeps_the_other_vendors_when_one_fails(tmp_path, monkeypatch):
    for name in ["OVH_CLIENT_ID", "OVH_CLIENT_SECRET", "OVH_PROJECT_ID"]:
        monkeypatch.delenv(name, raising=False)
    connection_string = f"sqlite:///{tmp_path / 'db.sqlite'}"
    args = ["--include-vendor", "hcloud", "--include-vendor", "ovh"]
    # hcloud has no managed databases, ovh fails without credentials
    args += [
        "--include-records",
        "compliance_frameworks",
        "--include-records",
        "database_storages",
    ]
    result = _pull(monkeypatch, connection_string, *args, "--jobs", "2")
    assert isinstance(result.exception, RuntimeError), result.output
    assert str(result.exception) == "Vendors failed due to errors: ovh"
    with Session(create_engine(connection_string)) as session:
        links = session.exec(select(VendorComplianceLink.vendor_id)).all()
    # the records of ovh stored before the error are dropped as well
    assert set(links) == {"hcloud"}


@pytest.mark.parametrize(
    "connection_string", ["sqlite://", "postgresql://localhost/sc"]
)
def test_pull_jobs_needs_an_sqlite_file(monkeypatch, connection_string):
    result = _pull(monkeypatch, connection_string, "--jobs", "2")
    assert result.exit_code == 2
    assert "--jobs needs an SQLite file" in result.output
