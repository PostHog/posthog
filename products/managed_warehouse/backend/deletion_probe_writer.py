from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, closing, contextmanager
from datetime import UTC, datetime
from threading import Event
from typing import TYPE_CHECKING
from uuid import uuid4

from trino.exceptions import TrinoUserError

from products.managed_warehouse.backend.trino_execution import TrinoQueryControl

if TYPE_CHECKING:
    from trino.dbapi import Connection

    Connect = Callable[[], AbstractContextManager[Connection]]

_APPEND_INTERVAL_SECONDS = 0.25
_MAX_APPENDS = 1000
_APPEND_TIMESTAMP = datetime(2025, 3, 1, tzinfo=UTC)


class AppendProgress:
    def __init__(self) -> None:
        self.issued_rows: list[tuple[object, ...]] = []
        self.count = 0
        self._inserts: list[str] = []
        self._control = TrinoQueryControl()

    def _write(self, connect: Connect, table: str, ready: Event, stop: Event) -> None:
        try:
            with connect() as connection, closing(connection.cursor()) as cursor:
                self._control.attach(cursor)
                insert = f'INSERT INTO {table} (team_id, uuid, "timestamp") VALUES (3, ?, ?)'
                while not stop.is_set():
                    if self.count >= _MAX_APPENDS:
                        raise RuntimeError("Concurrent writer reached its append limit before the probe finished")
                    identity = str(uuid4())
                    self.issued_rows.append((3, identity, None, None, _APPEND_TIMESTAMP, None, None, None, None))
                    try:
                        cursor.execute(insert, [identity, _APPEND_TIMESTAMP])
                        cursor.fetchall()
                    except TrinoUserError as error:
                        if self._control.cancelled.is_set() and error.error_name == "USER_CANCELED":
                            return
                        raise
                    self.count += 1
                    if cursor.query_id:
                        self._inserts.append(cursor.query_id)
                    ready.set()
                    stop.wait(_APPEND_INTERVAL_SECONDS)
        finally:
            self._control.finished.set()
            ready.set()

    def require_overlap(self, connection: Connection, mutations: list[str]) -> None:
        if not self._inserts or not mutations:
            raise RuntimeError("Inconclusive probe: missing Truffle query IDs")
        with closing(connection.cursor()) as cursor:
            cursor.execute(
                f"""SELECT 1 FROM system.runtime.tasks i
                    JOIN system.runtime.tasks m ON i.node_id = m.node_id
                    WHERE i.query_id IN ({",".join("?" for _ in self._inserts)})
                      AND m.query_id IN ({",".join("?" for _ in mutations)})
                      AND i.state = 'FINISHED' AND m.state = 'FINISHED'
                      AND greatest(i."start", m."start") < least(i."end", m."end")
                    LIMIT 1""",
                [*self._inserts, *mutations],
            )
            if not cursor.fetchall():
                raise RuntimeError(
                    "Inconclusive probe: no overlapping insert and mutation tasks on the same Truffle node"
                )


@contextmanager
def concurrent_appends(connect: Connect, table: str) -> Iterator[AppendProgress]:
    progress = AppendProgress()
    ready, stop = Event(), Event()
    failures: list[BaseException] = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(progress._write, connect, table, ready, stop)
        try:
            ready.wait()
            if progress.count:
                yield progress
            stop.set()
            wait([writer])
        except BaseException as exc:
            failures.append(exc)
            stop.set()
            progress._control.cancel()

    if (error := writer.exception()) is not None:
        failures.append(error)
    if len(failures) > 1:
        raise BaseExceptionGroup("Concurrent deletion probe failures", failures)
    if failures:
        raise failures[0]
