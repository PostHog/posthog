from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from threading import Event
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from unittest import TestCase
from unittest.mock import MagicMock

from trino.exceptions import TrinoUserError

from products.managed_warehouse.backend.deletion_probe_writer import concurrent_appends

if TYPE_CHECKING:
    from trino.dbapi import Connection


class TestConcurrentAppends(TestCase):
    def setUp(self) -> None:
        self.uri = f"file:{uuid4()}?mode=memory&cache=shared"
        self.db = sqlite3.connect(self.uri, uri=True, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE probe (team_id INTEGER, uuid TEXT, timestamp TEXT NOT NULL)")
        self.db.execute("INSERT INTO probe VALUES (1, 'control', CURRENT_TIMESTAMP)")
        self.running = Event()
        self.progressed = Event()
        self.closed = Event()

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        observed = 0

        def observe_insert() -> None:
            nonlocal observed
            if self.running.is_set():
                observed += 1
                if observed == 2:
                    self.progressed.set()

        with closing(sqlite3.connect(self.uri, uri=True, isolation_level=None)) as db:
            db.create_function("signal_progress", 0, observe_insert)
            connection = MagicMock()
            cursor = db.cursor()
            connection.cursor.return_value = MagicMock(wraps=cursor, query_id="append")
            connection.cursor.return_value.execute.side_effect = lambda sql, params=(): cursor.execute(
                sql, tuple(map(str, params))
            )
            try:
                yield connection
            finally:
                self.closed.set()

    def test_appends_continue_during_probe(self) -> None:
        self.db.execute("""CREATE TRIGGER notify AFTER INSERT ON probe
            BEGIN SELECT signal_progress(); END""")
        with concurrent_appends(self.connect, '"probe"') as progress:
            initial = progress.count
            assert initial >= 1
            self.running.set()
            assert self.progressed.wait(timeout=5)
            assert progress.count > initial
        rows = self.db.execute("SELECT uuid, date(timestamp) FROM probe WHERE team_id = 3").fetchall()
        assert {row[1] for row in rows} == {"2025-03-01"}
        assert len(rows) == len({UUID(row[0]) for row in rows}) == progress.count
        assert self.closed.is_set()

    def test_startup_failure_does_not_enter_probe(self) -> None:
        with (
            self.assertRaisesRegex(sqlite3.OperationalError, "no such table"),
            concurrent_appends(self.connect, '"missing"'),
        ):
            self.fail("Probe started without ingestion")
        assert self.closed.is_set()

    def test_interrupt_cancels_pending_append_before_closing(self) -> None:
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cancelled = Event()

        def insert(sql: str, params: object) -> None:
            if self.running.is_set():
                self.progressed.set()
                assert cancelled.wait(timeout=5)
                raise TrinoUserError({"errorName": "USER_CANCELED"})

        cursor.execute.side_effect = insert
        cursor.cancel.side_effect = cancelled.set
        with self.assertRaises(KeyboardInterrupt), concurrent_appends(lambda: nullcontext(connection), '"probe"'):
            self.running.set()
            assert self.progressed.wait(timeout=5)
            raise KeyboardInterrupt

    def test_probe_and_background_errors_are_both_reported(self) -> None:
        self.db.execute("""CREATE TRIGGER conflict BEFORE INSERT ON probe
            WHEN EXISTS (SELECT 1 FROM probe WHERE team_id = 3)
            BEGIN SELECT RAISE(ABORT, 'conflict'); END""")
        with self.assertRaises(ExceptionGroup) as errors, concurrent_appends(self.connect, '"probe"') as progress:
            assert self.closed.wait(timeout=5)
            raise ValueError("probe failed")
        assert progress.count == 1
        assert [str(exc) for exc in errors.exception.exceptions] == ["probe failed", "conflict"]
