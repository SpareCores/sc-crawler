"""Helpers to pull vendors in parallel, each in its own process.

SQLite allows only one writer at a time, and a vendor's transaction is open
during all its API calls, so vendors cannot write to the same file in parallel.
Instead, each process works on a [scratch copy][sc_crawler.parallel.scratch_session]
of its vendor's rows, and locks the shared database only for the few seconds of
reading and replacing those rows.
"""

import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from multiprocessing import current_process
from multiprocessing.managers import BaseManager, BaseProxy
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from typing import Iterator, List, Tuple

from rich.progress import TaskID
from sqlmodel import Session, SQLModel

from .logger import ProgressPanel
from .table_bases import ScModel
from .utils import create_sc_engine

_LOCK_TIMEOUT = 600
"""Seconds to wait for the other processes to release the shared database."""


def _replace_rows(
    source: str, target: str, models: List[ScModel], vendor_id: str
) -> None:
    """Replace the rows of SQLite tables in a single transaction.

    Args:
        source: Path of the SQLite file to read from.
        target: Path of the SQLite file to write to.
        models: Tables to copy. Only the rows of the vendor are replaced in the
            tables with a `vendor_id` column.
        vendor_id: Identifier of the vendor.
    """
    with closing(
        # accept `file:` URIs as well, like the main process does through SQLAlchemy
        sqlite3.connect(target, timeout=_LOCK_TIMEOUT, isolation_level=None, uri=True)
    ) as connection:
        connection.execute("ATTACH ? AS source", (source,))
        # take the write lock upfront: SQLite does not wait for the lock
        # when a transaction that started with a read wants to write
        connection.execute("BEGIN IMMEDIATE")
        for model in models:
            table = model.get_table_name()
            names = [column.name for column in model.__table__.columns]
            columns = ", ".join(f'"{name}"' for name in names)
            where, params = "", ()
            if "vendor_id" in names:
                where, params = "WHERE vendor_id = ?", (vendor_id,)
            connection.execute(f"DELETE FROM main.{table} {where}", params)
            connection.execute(
                f"INSERT INTO main.{table} ({columns}) "
                f"SELECT {columns} FROM source.{table} {where}",
                params,
            )
        connection.execute("COMMIT")


@contextmanager
def scratch_session(
    database: str, folder: str, vendor_id: str, models: List[ScModel]
) -> Iterator[Session]:
    """Session on a temporary copy of a vendor's rows, written back on success.

    The database is left unchanged if an exception is raised in the context.

    Args:
        database: Path of the shared SQLite file.
        folder: Path of the folder to create the scratch SQLite file in.
        vendor_id: Identifier of the vendor.
        models: Tables available in the session.
    """
    scratch = str(Path(folder) / f"{vendor_id}.db")
    engine = create_sc_engine(f"sqlite:///{scratch}")
    SQLModel.metadata.create_all(engine, tables=[m.__table__ for m in models])
    _replace_rows(database, scratch, models, vendor_id)
    with Session(engine) as session:
        yield session
    vendor_models = [m for m in models if "vendor_id" in m.__table__.columns]
    _replace_rows(scratch, database, vendor_models, vendor_id)


class _ProgressManager(BaseManager):
    """Lets the vendor processes update the progress bars of the main process."""


def share_progress_panel(panel: ProgressPanel) -> Tuple[BaseProxy, BaseProxy]:
    """Serve the progress bars of a panel to other processes from a thread.

    Returns:
        Picklable proxies of the `vendors` and `tasks` progress bars, to be
            wrapped in [BatchedProgress][sc_crawler.parallel.BatchedProgress].
    """
    methods = ["add_task", "update", "stop_task"]
    for name in ["vendors", "tasks"]:
        _ProgressManager.register(
            name, callable=lambda name=name: getattr(panel, name), exposed=methods
        )
    authkey = current_process().authkey
    server = _ProgressManager(authkey=authkey).get_server()
    Thread(target=server.serve_forever, daemon=True).start()
    manager = _ProgressManager(address=server.address, authkey=authkey)
    manager.connect()
    return manager.vendors(), manager.tasks()


class BatchedProgress:
    """Progress bars of the main process, updated from a vendor process.

    Each update waits for the main process, which is slow when done for each
    record, so the advances are summed up and sent at most 10 times a second.
    """

    def __init__(self, proxy: BaseProxy):
        self._proxy = proxy
        self._advances = Counter()
        self._last_sent = 0.0
        self._lock = Lock()

    def add_task(self, description: str, **kwargs) -> TaskID:
        """Add a progress bar."""
        return self._proxy.add_task(description, **kwargs)

    def update(self, task_id: TaskID, advance: float = 0, **kwargs) -> None:
        """Advance a progress bar, sent right away if anything else is updated as well."""
        with self._lock:
            self._advances[task_id] += advance
            if kwargs or monotonic() - self._last_sent > 0.1:
                self._proxy.update(
                    task_id, advance=self._advances.pop(task_id), **kwargs
                )
                self._last_sent = monotonic()

    def stop_task(self, task_id: TaskID) -> None:
        """Stop the timer of a progress bar."""
        self._proxy.stop_task(task_id)
