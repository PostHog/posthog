from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, closing, contextmanager
from datetime import UTC, datetime
from threading import Event
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from trino.dbapi import Connection

    Connect = Callable[[], AbstractContextManager[Connection]]

_APPEND_INTERVAL_SECONDS = 0.25
_MAX_APPENDS = 1000
_APPEND_TIMESTAMP = datetime(2025, 3, 1, tzinfo=UTC)


class AppendProgress:
    def __init__(self) -> None:
        self._completed: list[str] = []
        self._inserts: list[str] = []

    @property
    def count(self) -> int:
        return len(self._completed)

    def expected_rows(self) -> Iterator[tuple[object, ...]]:
        for identity in self._completed:
            yield (3, identity, None, None, _APPEND_TIMESTAMP, None, None, None, None)

    def _write(self, connect: Connect, table: str, ready: Event, stop: Event) -> None:
        try:
            with connect() as connection, closing(connection.cursor()) as cursor:
                insert = f'INSERT INTO {table} (team_id, uuid, "timestamp") VALUES (3, ?, ?)'
                while not stop.is_set():
                    if self.count >= _MAX_APPENDS:
                        raise RuntimeError("Concurrent writer reached its append limit before the probe finished")
                    identity = str(uuid4())
                    cursor.execute(insert, [identity, _APPEND_TIMESTAMP])
                    cursor.fetchall()
                    self._completed.append(identity)
                    if cursor.query_id:
                        self._inserts.append(cursor.query_id)
                    ready.set()
                    stop.wait(_APPEND_INTERVAL_SECONDS)
        finally:
            ready.set()

    def require_overlap(self, connection: Connection, mutations: list[str]) -> None:
        if not self._inserts or not mutations:
            raise RuntimeError("Inconclusive probe: missing Trino query IDs")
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
                    "Inconclusive probe: no overlapping insert and mutation tasks on the same Trino node"
                )

    def verify(self, connection: Connection, table: str) -> None:
        with closing(connection.cursor()) as cursor:
            query = f'SELECT uuid, "timestamp" FROM {table} WHERE team_id = 3'
            cursor.execute(query)
            actual = Counter(tuple(row) for row in cursor.fetchall())
        expected = Counter((identity, _APPEND_TIMESTAMP) for identity in self._completed)
        if actual != expected:
            raise RuntimeError(
                f"Concurrent append verification failed: {(expected - actual).total()} missing, "
                f"{(actual - expected).total()} unexpected"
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
        except BaseException as exc:
            failures.append(exc)
        finally:
            stop.set()

    if (error := writer.exception()) is not None:
        failures.append(error)
    if progress.count:
        try:
            with connect() as connection:
                progress.verify(connection, table)
        except Exception as exc:
            failures.append(exc)
    if len(failures) > 1:
        raise BaseExceptionGroup("Concurrent deletion probe failures", failures)
    if failures:
        raise failures[0]
