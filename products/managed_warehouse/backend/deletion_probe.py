from __future__ import annotations

from contextlib import closing
from typing import TYPE_CHECKING
from uuid import uuid4

from products.managed_warehouse.backend.deletion_probe_cases import run_cases
from products.managed_warehouse.backend.deletion_probe_writer import concurrent_appends

if TYPE_CHECKING:
    from products.managed_warehouse.backend.deletion_probe_writer import Connect


def run_probe(connect: Connect, *, concurrent: bool) -> dict[str, object]:
    with connect() as connection, closing(connection.cursor()) as cursor:
        table = f'"deletion_probe"."events_{uuid4().hex}"'
        try:
            cursor.execute(f"""CREATE TABLE {table} (
                team_id BIGINT, uuid VARCHAR, person_id VARCHAR, event VARCHAR,
                "timestamp" TIMESTAMP(6) WITH TIME ZONE, inserted_at TIMESTAMP(6) WITH TIME ZONE,
                _inserted_at TIMESTAMP(6) WITH TIME ZONE, properties VARCHAR, person_properties VARCHAR
            ) WITH (partitioning = ARRAY['day(timestamp)'])""")
            cursor.fetchall()
        except Exception as error:
            error.add_note(f"Could not confirm creation of {table}. Check the catalog before cleaning up.")
            raise

        try:
            if concurrent:
                with concurrent_appends(connect, table) as writer:
                    timings = run_cases(connection, table, writer)
                return {"seconds": timings, "verified_appends": writer.count}
            return {"seconds": run_cases(connection, table)}
        finally:
            cursor.execute(f"DROP TABLE {table}")
            cursor.fetchall()
