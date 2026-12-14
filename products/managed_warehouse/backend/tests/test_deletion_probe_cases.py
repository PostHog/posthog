from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from threading import current_thread, main_thread
from typing import cast
from uuid import uuid4

import pytest
from unittest.mock import MagicMock

from django.core.management import CommandError, call_command
from django.test import override_settings

import duckdb
from trino.dbapi import Connection

from products.managed_warehouse.backend.deletion_probe import run_probe
from products.managed_warehouse.backend.deletion_probe_cases import run_cases
from products.managed_warehouse.backend.deletion_probe_writer import AppendProgress
from products.managed_warehouse.backend.management.commands import check_warehouse_deletions


def test_deletion_probe_preserves_controls_and_detects_duplicate_rows() -> None:
    with duckdb.connect(":memory:") as db:
        db.execute("""CREATE TABLE probe (
            team_id BIGINT, uuid VARCHAR, person_id VARCHAR, event VARCHAR,
            "timestamp" TIMESTAMPTZ, inserted_at TIMESTAMPTZ, _inserted_at TIMESTAMPTZ,
            properties VARCHAR, person_properties VARCHAR
        )""")
        connection = cast(Connection, db)
        table = '"memory"."main"."probe"'
        timings = run_cases(connection, table)["seconds"]
        assert isinstance(timings, dict)
        assert set(timings) == {
            "seed",
            "adhoc_uuid",
            "direct_uuid",
            "person",
            "named_events",
            "all_events",
            "property_rewrite",
            "retention",
            "team_purge",
        }
        assert db.execute("SELECT team_id, count(*) FROM probe GROUP BY team_id ORDER BY team_id").fetchall() == [
            (2, 24),
        ]
        db.execute("INSERT INTO probe (team_id, uuid) VALUES (3, 'direct'), (NULL, 'direct')")
        with pytest.raises(AssertionError, match="seed: missing 0 rows, unexpected 26 rows") as error:
            run_cases(connection, table)
        assert str(error.value).count("team_id=") == 3
        assert "properties" not in str(error.value)


@pytest.mark.parametrize(
    "scenario, failure, message",
    [
        ("overlap", None, ""),
        ("serial", RuntimeError, "Inconclusive"),
        ("different_node", RuntimeError, "Inconclusive"),
        ("hidden_append", AssertionError, "adhoc_uuid: missing [1-9]"),
        ("mid_delete_append", AssertionError, "adhoc_uuid: missing 1 rows.*uuid=mid-delete"),
        ("misrouted", AssertionError, "adhoc_uuid: missing 0 rows, unexpected 1 rows"),
        (
            "restored_person",
            AssertionError,
            r"retention: .*unexpected 1 rows.*team_id=1, uuid=person, timestamp=.+, inserted_at=.+",
        ),
        ("restored", AssertionError, "after writer stopped"),
        ("lost_control", AssertionError, "after writer stopped"),
        ("timestamp", AssertionError, "after writer stopped"),
        ("identity", AssertionError, "after writer stopped"),
        ("drop", ConnectionError, "lost response"),
        ("unexpected", AssertionError, "team_purge: missing 0 rows, unexpected 1 rows"),
        ("null_team", AssertionError, "after writer stopped"),
        ("rerouted", RuntimeError, "destination changed"),
    ],
)
def test_probe_verifies_destination_overlap_and_survivors(
    scenario: str, failure: type[Exception] | None, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if scenario == "mid_delete_append":
        progress = AppendProgress()
        monkeypatch.setattr(
            "products.managed_warehouse.backend.deletion_probe_cases.concurrent_appends",
            lambda connect, table: nullcontext(progress),
        )
    with duckdb.connect(":memory:") as db:
        db.execute("CREATE SCHEMA deletion_probe")
        db.execute("ATTACH ':memory:' AS trino_system")
        db.execute("CREATE SCHEMA trino_system.runtime")
        db.execute(
            'CREATE TABLE trino_system.runtime.tasks (query_id VARCHAR, node_id VARCHAR, "start" INT, "end" INT, state VARCHAR)'
        )
        db.execute(
            "INSERT INTO trino_system.runtime.tasks VALUES ('DELETE', 'a', 3, 5, 'FINISHED'), ('INSERT', ?, ?, 7, 'FINISHED')",
            ["b" if scenario == "different_node" else "a", 5 if scenario == "serial" else 4],
        )
        table = ""

        @contextmanager
        def connect() -> Iterator[Connection]:
            if table and current_thread() == main_thread():
                raise ConnectionError("No further credentials available")
            connection = MagicMock(spec=Connection)
            connection.catalog = "development"
            connection.host = (
                "probe.dw.dev.postwh.com" if scenario != "rerouted" or not table else "other.dw.dev.postwh.com"
            )
            connection.port = 443
            with db.cursor() as session:
                cursor = connection.cursor.return_value
                next_read = ""

                def execute(sql: str, params: object = None) -> None:
                    nonlocal table, next_read
                    cursor.query_id = sql.split()[0]
                    if sql.startswith("CREATE"):
                        table = sql.split()[2]
                        sql = sql.split(" WITH (partitioning")[0].replace("TIMESTAMP(6) WITH TIME ZONE", "TIMESTAMPTZ")
                    if sql.startswith("DROP") and scenario == "drop":
                        raise ConnectionError("lost response")
                    if next_read and sql.startswith("SELECT"):
                        sql = f"SELECT * FROM ({sql}) {next_read}"
                        next_read = ""
                    if sql.startswith("DELETE") and "uuid = ?" in sql and "inserted_at" in sql:
                        if scenario == "mid_delete_append":
                            stamp = datetime(2025, 3, 1, tzinfo=UTC)
                            session.execute(
                                f'INSERT INTO {table} (team_id, uuid, "timestamp") VALUES (3, ?, ?)',
                                ["mid-delete", stamp],
                            )
                            progress.issued_rows.append((3, "mid-delete", None, None, stamp, None, None, None, None))
                            progress._inserts.append("INSERT")
                            progress.count += 1
                        next_read = {
                            "hidden_append": "WHERE team_id <> 3",
                            "mid_delete_append": "WHERE uuid <> 'mid-delete'",
                            "misrouted": (
                                f"UNION ALL SELECT * REPLACE (3 AS team_id) FROM {table} "
                                "WHERE team_id = 2 AND uuid = 'queued' AND inserted_at IS NULL"
                            ),
                        }.get(scenario, "")
                    if scenario == "restored_person" and sql.endswith('AND "timestamp" < ?') and ">=" not in sql:
                        session.execute(f"""INSERT INTO {table}
                            SELECT * REPLACE (1 AS team_id) FROM {table}
                            WHERE team_id = 2 AND uuid = 'person' ORDER BY "timestamp" LIMIT 1""")
                    session.execute(sql.replace("system.runtime.tasks", "trino_system.runtime.tasks"), params)
                    if scenario == "unexpected" and sql.endswith("WHERE team_id = ?") and sql.startswith("DELETE"):
                        session.execute(f"INSERT INTO {table} (team_id) VALUES (99)")

                cursor.execute.side_effect = execute
                cursor.fetchall.side_effect = session.fetchall
                yield connection
                if current_thread() != main_thread():
                    if scenario == "restored":
                        assert session.execute(f"SELECT count(*) FROM {table} WHERE team_id = 1").fetchall()[0][0] > 0
                        session.execute(f"INSERT INTO {table} (team_id) VALUES (1)")
                    corruption = {
                        "null_team": f"INSERT INTO {table} (team_id) VALUES (NULL)",
                        "lost_control": f"DELETE FROM {table} WHERE team_id = 2",
                        "timestamp": f'UPDATE {table} SET "timestamp" = NULL WHERE team_id = 3',
                        "identity": f"UPDATE {table} SET uuid = 'replacement' WHERE team_id = 3",
                    }
                    if scenario in corruption:
                        session.execute(corruption[scenario])

        if failure:
            with pytest.raises(failure, match=message) as error:
                run_probe(connect, concurrent=scenario != "drop")
            if scenario == "drop":
                assert f"development.{table}" in str(error.value.__notes__)
        else:
            result = run_probe(connect, concurrent=True)
            assert result["verified_appends"]
            assert result["overlap_evidence"] == "query_tasks_only"


@pytest.mark.parametrize(
    "debug, backend, message", [(False, "hoglake", "development environment"), (True, "ducklake", "HogLake catalog")]
)
def test_command_refuses_unsupported_environment(
    debug: bool, backend: str, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check_warehouse_deletions, "trino_backend_for", lambda organization_id: backend)
    monkeypatch.setattr(
        check_warehouse_deletions, "run_probe", MagicMock(side_effect=AssertionError("Unexpected probe"))
    )
    with override_settings(DEBUG=debug), pytest.raises(CommandError, match=message):
        call_command(check_warehouse_deletions.Command(), organization_id=uuid4(), skip_checks=True)


@pytest.mark.parametrize(
    "host", ["probe.dw.us.postwh.com", "probe.dw.eu.postwh.com", "probe.dw.dev.postwh.com.example.com"]
)
def test_probe_refuses_non_development_hosts_before_sql(host: str) -> None:
    connection = MagicMock(spec=Connection, host=host, port=443, catalog="test")
    connection.cursor.return_value.execute.side_effect = AssertionError("Unexpected SQL")
    with pytest.raises(RuntimeError, match="development warehouse"):
        run_probe(lambda: nullcontext(connection), concurrent=False)


@pytest.mark.parametrize("failure_at", ["CREATE", "INSERT", "SELECT", "interrupt"])
def test_probe_only_drops_its_own_confirmed_table(failure_at: str) -> None:
    connection = MagicMock(spec=Connection)
    connection.catalog = "development"
    connection.host = "probe.dw.dev.postwh.com"
    connection.port = 443
    statements: list[str] = []

    def execute(sql: str, *args: object) -> None:
        statements.append(sql)
        if sql.startswith(failure_at):
            raise RuntimeError("warehouse refused statement")

    connection.cursor.return_value.execute.side_effect = execute
    if failure_at == "interrupt":
        connection.cursor.return_value.fetchall.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt) as interrupted:
            run_probe(lambda: nullcontext(connection), concurrent=False)
        assert f"development.{statements[0].split()[2]}" in str(interrupted.value.__notes__)
    else:
        with pytest.raises(RuntimeError, match="warehouse refused statement"):
            run_probe(lambda: nullcontext(connection), concurrent=failure_at == "SELECT")
    if failure_at == "SELECT":
        assert len(statements) == 1 and "system.runtime.tasks" in statements[0]
        return
    table = statements[0].split()[2]
    assert table.startswith('"deletion_probe"."events_')
    drops = [sql for sql in statements if sql.startswith("DROP")]
    assert drops == ([f"DROP TABLE {table}"] if failure_at == "INSERT" else [])
