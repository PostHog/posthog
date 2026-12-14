from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from threading import current_thread, main_thread
from typing import cast

import pytest
from unittest.mock import MagicMock

import duckdb
from trino.dbapi import Connection

from products.managed_warehouse.backend.deletion_probe import run_probe
from products.managed_warehouse.backend.deletion_probe_cases import run_cases


def test_deletion_probe_preserves_controls_and_detects_duplicate_rows() -> None:
    with duckdb.connect(":memory:") as db:
        db.execute("""CREATE TABLE probe (
            team_id BIGINT, uuid VARCHAR, person_id VARCHAR, event VARCHAR,
            "timestamp" TIMESTAMPTZ, inserted_at TIMESTAMPTZ, _inserted_at TIMESTAMPTZ,
            properties VARCHAR, person_properties VARCHAR
        )""")
        db.execute("INSERT INTO probe (team_id, uuid) VALUES (3, 'direct')")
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
            (2, 22),
            (3, 1),
        ]
        with pytest.raises(AssertionError, match="seed: missing 0 rows, unexpected 22 rows"):
            run_cases(connection, table)


@pytest.mark.parametrize(
    "scenario", ["overlap", "serial", "different_node", "restored", "lost_control", "timestamp", "drop"]
)
def test_concurrent_probe_requires_overlapping_tasks_and_final_controls(scenario: str) -> None:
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
            connection = MagicMock(spec=Connection)
            connection.catalog = "development"
            with db.cursor() as session:
                cursor = connection.cursor.return_value

                def execute(sql: str, params: object = None) -> None:
                    nonlocal table
                    cursor.query_id = sql.split()[0]
                    if sql.startswith("CREATE"):
                        table = sql.split()[2]
                        sql = sql.split(" WITH (partitioning")[0].replace("TIMESTAMP(6) WITH TIME ZONE", "TIMESTAMPTZ")
                    if sql.startswith("DROP") and scenario == "drop":
                        raise ConnectionError("lost response")
                    session.execute(sql.replace("system.runtime.tasks", "trino_system.runtime.tasks"), params)

                cursor.execute.side_effect = execute
                cursor.fetchall.side_effect = session.fetchall
                yield connection
                if current_thread() != main_thread():
                    if scenario == "restored":
                        assert session.execute(f"SELECT count(*) FROM {table} WHERE team_id = 1").fetchone()[0] > 0
                        session.execute(f"INSERT INTO {table} (team_id) VALUES (1)")
                    if scenario == "lost_control":
                        session.execute(f"DELETE FROM {table} WHERE team_id = 2")
                    if scenario == "timestamp":
                        session.execute(f'UPDATE {table} SET "timestamp" = NULL WHERE team_id = 3')

        if scenario in ("restored", "lost_control"):
            with pytest.raises(AssertionError, match="after writer stopped"):
                run_probe(connect, concurrent=True)
        elif scenario == "timestamp":
            with pytest.raises(RuntimeError, match="append verification failed"):
                run_probe(connect, concurrent=True)
        elif scenario == "drop":
            with pytest.raises(ConnectionError) as error:
                run_probe(connect, concurrent=False)
            assert f"development.{table}" in str(error.value.__notes__)
        elif scenario == "overlap":
            result = run_probe(connect, concurrent=True)
            assert result["verified_appends"]
            assert result["overlap_evidence"] == "query_tasks_only"
        else:
            with pytest.raises(RuntimeError, match="Inconclusive"):
                run_probe(connect, concurrent=True)


@pytest.mark.parametrize("failure_at", ["CREATE", "INSERT"])
def test_probe_only_drops_its_own_confirmed_table(failure_at: str) -> None:
    connection = MagicMock(spec=Connection)
    connection.catalog = "development"
    statements: list[str] = []

    def execute(sql: str, *args: object) -> None:
        statements.append(sql)
        if sql.startswith(failure_at):
            raise RuntimeError("warehouse refused statement")

    connection.cursor.return_value.execute.side_effect = execute
    with pytest.raises(RuntimeError, match="warehouse refused statement"):
        run_probe(lambda: nullcontext(connection), concurrent=False)
    table = statements[0].split()[2]
    assert table.startswith('"deletion_probe"."events_')
    drops = [sql for sql in statements if sql.startswith("DROP")]
    assert drops == ([] if failure_at == "CREATE" else [f"DROP TABLE {table}"])
