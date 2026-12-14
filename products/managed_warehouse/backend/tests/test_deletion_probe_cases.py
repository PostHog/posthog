from contextlib import nullcontext
from typing import cast

import pytest
from unittest.mock import MagicMock

import duckdb
from trino.dbapi import Connection

from products.managed_warehouse.backend.deletion_probe import run_probe
from products.managed_warehouse.backend.deletion_probe_cases import run_cases
from products.managed_warehouse.backend.deletion_probe_writer import AppendProgress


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
        timings = run_cases(connection, table)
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
        db.execute("DELETE FROM probe WHERE team_id = 2")
        with pytest.raises(RuntimeError, match="no append completed"):
            run_cases(connection, table, AppendProgress())
        with pytest.raises(AssertionError, match="seed: missing 0 rows, unexpected 22 rows"):
            run_cases(connection, table)


@pytest.mark.parametrize("failure_at", ["CREATE", "INSERT"])
def test_probe_only_drops_its_own_confirmed_table(failure_at: str) -> None:
    connection = MagicMock(spec=Connection)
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
