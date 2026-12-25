import json
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, create_engine, select
from typer.testing import CliRunner

from sc_crawler.cli import cli, supported_vendors
from sc_crawler.parallel import BatchedProgress, scratch_session
from sc_crawler.table_fields import HashableDict, ResourceType, Status
from sc_crawler.tables import (
    BenchmarkScore,
    Region,
    Vendor,
    VendorComplianceLink,
    tables,
)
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


def test_scratch_session_accepts_file_uris(database, tmp_path):
    with scratch_session(f"file:{database}", tmp_path, "hcloud", tables) as session:
        session.add(_region("hcloud", "fsn1"))
        session.commit()
    assert ("hcloud", "fsn1") in _regions(database)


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
    "connection_string",
    ["sqlite://", "sqlite:///:memory:", "postgresql://localhost/sc"],
)
def test_pull_jobs_needs_an_sqlite_file(monkeypatch, connection_string):
    result = _pull(monkeypatch, connection_string, "--jobs", "2")
    assert result.exit_code == 2
    assert "--jobs needs an SQLite file" in result.output


def test_pull_jobs_keeps_the_scores_when_not_pulling_servers(tmp_path, monkeypatch):
    connection_string = f"sqlite:///{tmp_path / 'scores.sqlite'}"
    args = ["--include-vendor", "hcloud", "--include-records", "compliance_frameworks"]
    result = _pull(monkeypatch, connection_string, *args)
    assert result.exit_code == 0, result.output
    with Session(create_engine(connection_string)) as session:
        session.add(
            BenchmarkScore(
                vendor_id="hcloud",
                benchmark_id="bogomips",
                resource_type=ResourceType.SERVER,
                resource_id="1",
                config=HashableDict(),
                score=42,
            )
        )
        session.commit()
    result = _pull(monkeypatch, connection_string, *args, "--jobs", "2")
    assert result.exit_code == 0, result.output
    with Session(create_engine(connection_string)) as session:
        score = session.exec(select(BenchmarkScore)).one()
        assert (score.score, score.status) == (42, Status.ACTIVE)


# The vendor processes import the main module, so the vendors can be replaced only
# in a script. Args: the action of the gcp vendor, folder, and the `pull` options.
_SCRIPT = """
import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from sc_crawler import cli, tables

action, folder = sys.argv[1:3]


def resources(kind):
    def inventory(vendor):
        Path(folder, f"{vendor.vendor_id}.pid").write_text(str(os.getpid()))
        if vendor.vendor_id == "gcp" and action == "die":
            os._exit(1)
        if action in ["sleep", "interrupt"]:
            time.sleep(60)
        if vendor.vendor_id == "gcp" and action == "profiles":
            time.sleep(1)
        fields = ["name", "api_reference", "display_name", "description", f"{kind}_id"]
        item = dict.fromkeys(fields, "small") | {
            "vendor_id": vendor.vendor_id,
            "vcpus": 1,
            "cpu_allocation": "Dedicated",
            "cpu_architecture": "x86_64",
            "memory_amount": 1024,
        }
        return [item]

    return inventory


def scores(kind, resource):
    # the data is downloaded only once, by the main process
    assert os.environ["SC_CRAWLER_INSPECTOR_DATA_PATH"] == folder
    score = {
        "vendor_id": resource.vendor_id,
        "benchmark_id": "bogomips",
        "resource_type": kind,
        "resource_id": "small",
        "score": len(resource.vendor_id),
    }
    if action == "profiles":
        score["benchmark_id"] = "openssl"
        score["config"] = {"algo": "AES-256-CBC", "block_size": 16384}
        score["score"] = {"hcloud": 600, "gcp": 300}[resource.vendor_id]
    return [score]


tables.Vendor._get_methods = lambda self: SimpleNamespace(
    inventory_servers=resources("server"), inventory_databases=resources("database")
)
tables.inspect_update_server_dict = lambda server: server
tables.inspect_server_benchmarks = lambda server: scores("server", server)
tables.inspect_database_benchmarks = lambda database: scores("database", database)
cli.inspector_task_images = lambda: {}

if __name__ == "__main__":
    if action == "interrupt":
        submit = cli.ProcessPoolExecutor.submit

        def interrupted_submit(*args):
            submit(*args)
            while not list(Path(folder).glob("*.pid")):
                time.sleep(0.1)
            os.kill(os.getpid(), signal.SIGINT)

        cli.ProcessPoolExecutor.submit = interrupted_submit
    cli.cli(sys.argv[3:])
"""


def _start_script(tmp_path, monkeypatch, action, jobs):
    # short path, as the length of socket paths in TMPDIR is limited
    folder = Path(mkdtemp(dir=tmp_path.parent))
    (folder / "downloaded.zip").touch()
    script = tmp_path / "script.py"
    script.write_text(_SCRIPT)
    for name in ["INSPECTOR", "DESCRIPTIONS"]:
        monkeypatch.setenv(f"SC_CRAWLER_{name}_DATA_PATH", str(folder))
    monkeypatch.setenv("TMPDIR", str(folder))
    monkeypatch.setenv("COLUMNS", "300")
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    options = ["--connection-string", f"sqlite:///{folder / 'db.sqlite'}"]
    options += ["--include-vendor", "hcloud", "--include-vendor", "gcp"]
    options += ["--include-records", "servers", "--include-records", "databases"]
    process = subprocess.Popen(
        [sys.executable, script, action, folder, "pull", *options, "--jobs", jobs],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return process, folder


def _rows(folder, table):
    with sqlite3.connect(folder / "db.sqlite") as connection:
        connection.row_factory = sqlite3.Row
        rows = [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]
    for row in rows:
        row.pop("observed_at")
    return sorted(rows, key=json.dumps)


def test_pull_jobs_servers_and_databases(tmp_path, monkeypatch):
    folders = {}
    for jobs in ["1", "2"]:
        process, folders[jobs] = _start_script(tmp_path, monkeypatch, "run", jobs)
        output, _ = process.communicate(timeout=60)
        assert process.returncode == 0, output
        pids = {path.read_text() for path in folders[jobs].glob("*.pid")}
        if jobs == "1":
            assert pids == {str(process.pid)}
        else:
            # a process can pull both vendors if the other one starts slowly
            assert pids and str(process.pid) not in pids
    for table, count in [("server", 2), ("database", 2), ("benchmark_score", 4)]:
        rows = _rows(folders["2"], table)
        assert len(rows) == count
        assert rows == _rows(folders["1"], table)


def test_pull_jobs_workload_profiles_use_the_scores_of_all_vendors(
    tmp_path, monkeypatch
):
    process, folder = _start_script(tmp_path, monkeypatch, "profiles", "2")
    output, _ = process.communicate(timeout=60)
    assert process.returncode == 0, output
    with sqlite3.connect(folder / "db.sqlite") as connection:
        profiles = connection.execute(
            "SELECT vendor_id, score_breakdown, observed_at FROM benchmark_score "
            "WHERE benchmark_id = 'workload_profile:web' AND status = 'ACTIVE'"
        ).fetchall()
        last_raw_score = connection.execute(
            "SELECT max(observed_at) FROM benchmark_score WHERE benchmark_id = 'openssl'"
        ).fetchone()[0]
    normalized = {}
    for vendor_id, breakdown, observed_at in profiles:
        # computed only after the slower vendor was also done
        assert observed_at > last_raw_score
        [openssl] = [
            component
            for component in json.loads(breakdown)["components"]
            if component["raw"] is not None
        ]
        # median of the 600 and 300 scores of the two vendors
        assert openssl["reference"] == 450
        normalized[vendor_id] = openssl["normalized"]
    assert normalized == {"hcloud": 1.3, "gcp": 0.67}


def test_pull_jobs_names_the_vendors_of_killed_processes(tmp_path, monkeypatch):
    process, _ = _start_script(tmp_path, monkeypatch, "die", "2")
    output, _ = process.communicate(timeout=60)
    assert process.returncode == 1
    assert "RuntimeError: A vendor process was killed" in output
    assert "gcp" in output.split("unfinished vendors: ")[-1]


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_pull_jobs_stops_the_vendor_processes(tmp_path, monkeypatch, signum):
    process, folder = _start_script(tmp_path, monkeypatch, "sleep", "2")
    deadline = time.monotonic() + 40
    while len(list(folder.glob("*.pid"))) < 2 and time.monotonic() < deadline:
        time.sleep(0.1)
    assert list(folder.glob("sc-crawler-*/hcloud.db"))
    process.send_signal(signum)
    # the output is open until all processes using it exit
    output, _ = process.communicate(timeout=20)
    assert process.returncode == 130, output
    assert not list(folder.glob("sc-crawler-*"))


def test_pull_jobs_stops_when_interrupted_while_starting_the_vendors(
    tmp_path, monkeypatch
):
    process, folder = _start_script(tmp_path, monkeypatch, "interrupt", "2")
    output, _ = process.communicate(timeout=40)
    assert process.returncode == 130, output
    assert not list(folder.glob("sc-crawler-*"))
