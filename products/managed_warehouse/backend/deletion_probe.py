from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

from products.managed_warehouse.backend.deletion_probe_cases import run_cases

if TYPE_CHECKING:
    from trino.dbapi import Connection

    from products.managed_warehouse.backend.deletion_probe_writer import Connect


def run_probe(connect: Connect, *, concurrent: bool) -> dict[str, object]:
    with connect() as connection, closing(connection.cursor()) as cursor:
        if connection.port != 443 or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.dw\.dev\.postwh\.com", connection.host.lower()
        ):
            raise RuntimeError("Choose a hosted development warehouse for the deletion probe.")

        @contextmanager
        def reconnect() -> Iterator[Connection]:
            with connect() as other:
                if (other.host, other.port, other.catalog) != (connection.host, connection.port, connection.catalog):
                    raise RuntimeError("The development warehouse destination changed during the probe.")
                yield other

        if concurrent:
            cursor.execute('SELECT query_id, node_id, state, "start", "end" FROM system.runtime.tasks LIMIT 0')
            cursor.fetchall()

        table = f'"deletion_probe"."events_{uuid4().hex}"'
        try:
            cursor.execute(f"""CREATE TABLE {table} (
                team_id BIGINT, uuid VARCHAR, person_id VARCHAR, event VARCHAR,
                "timestamp" TIMESTAMP(6) WITH TIME ZONE, inserted_at TIMESTAMP(6) WITH TIME ZONE,
                _inserted_at TIMESTAMP(6) WITH TIME ZONE, properties VARCHAR, person_properties VARCHAR
            ) WITH (partitioning = ARRAY['day(timestamp)'])""")
            cursor.fetchall()
        except (Exception, KeyboardInterrupt) as error:
            error.add_note(
                f"Could not confirm creation of {connection.catalog}.{table}. Check the catalog before cleaning up."
            )
            raise

        try:
            return run_cases(connection, table, reconnect if concurrent else None)
        finally:
            try:
                cursor.execute(f"DROP TABLE {table}")
                cursor.fetchall()
            except (Exception, KeyboardInterrupt) as error:
                error.add_note(
                    f"Could not confirm removal of {connection.catalog}.{table}. Check the catalog before cleaning up."
                )
                raise
