from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from itertools import islice
from time import perf_counter
from typing import TYPE_CHECKING

from products.managed_warehouse.backend.deletion_probe_writer import concurrent_appends

if TYPE_CHECKING:
    from trino.dbapi import Connection

    from products.managed_warehouse.backend.deletion_probe_writer import AppendProgress, Connect


_COLUMNS = 'team_id, uuid, person_id, event, "timestamp", inserted_at, _inserted_at, properties, person_properties'
_PROPERTIES = '{"remove":1,"keep":2,"$set":{"remove":1,"keep":4},"$set_once":{"remove":1,"keep":6}}'
_PERSON_PROPERTIES = '{"remove":7,"keep":8}'


def _sample(rows: Counter[tuple[object, ...]]) -> list[str]:
    return [
        f"team_id={row[0]}, uuid={row[1]}, timestamp={row[4]}, inserted_at={row[5]}, count={count}"
        for row, count in islice(rows.items(), 3)
    ]


def _verify_rows(
    connection: Connection,
    table: str,
    operation: str,
    expected: Iterable[tuple[object, ...]],
    writer: AppendProgress | None,
    confirmed: int,
) -> None:
    wanted = Counter(expected)
    if writer:
        wanted.update(writer.issued_rows[:confirmed])
    with closing(connection.cursor()) as reader:
        reader.execute(f"SELECT {_COLUMNS} FROM {table}")
        rows = reader.fetchall()
        optional = writer.issued_rows[confirmed:] if writer else []
    actual = Counter(tuple(row) for row in rows)
    missing = wanted - actual
    unexpected = actual - wanted - Counter(optional)
    if missing or unexpected:
        raise AssertionError(
            f"{operation}: missing {missing.total()} rows, unexpected {unexpected.total()} rows; "
            f"missing sample: {_sample(missing)}; unexpected sample: {_sample(unexpected)}"
        )


def run_cases(connection: Connection, table: str, connect: Connect | None = None) -> dict[str, object]:
    retention = datetime(2025, 3, 1, tzinfo=UTC)
    cutoff = retention + timedelta(hours=1)
    tick = timedelta(microseconds=1)
    before, after = cutoff - tick, cutoff + tick
    start = retention + timedelta(days=1)
    middle = start + timedelta(days=1)
    end = middle + timedelta(days=1)
    exported = end + timedelta(days=1)

    cases = {
        "queued_old": ("queued", "other", "view", after, before),
        "queued_equal": ("queued", "other", "view", after, cutoff),
        "queued_null": ("queued", "other", "view", after, None),
        "queued_new": ("queued", "other", "view", after, after),
        "direct_old": ("direct", "other", "view", cutoff, before),
        "direct_new": ("direct", "other", "view", after, after),
        "person_old": ("person", "reused", "view", before, before),
        "person_equal": ("person", "reused", "view", cutoff, cutoff),
        "person_null": ("legacy", "reused", "view", cutoff, None),
        "person_late": ("late", "reused", "view", before, after),
        "person_future": ("future", "reused", "view", after, before),
        "named_before": ("range", "other", "view", start - tick, after),
        "named_start": ("range", "other", "view", start, after),
        "named_inside": ("range", "other", "view", middle - tick, after),
        "named_other": ("range", "other", "click", start, after),
        "all_start": ("range", "other", "view", middle, after),
        "all_other": ("range", "other", "click", end - tick, after),
        "all_end": ("range", "other", "click", end, after),
        "rewrite_old": ("props", "other", "edit", cutoff, before),
        "rewrite_null": ("props", "other", "edit", cutoff, None),
        "rewrite_equal": ("props", "other", "edit", cutoff, cutoff),
        "rewrite_new": ("props", "other", "edit", cutoff, after),
        "expired": ("monthly", "other", "view", retention - tick, after),
        "retained": ("monthly", "other", "view", retention, before),
    }
    expected = {
        (team, label): (team, *fields, exported, _PROPERTIES, _PERSON_PROPERTIES)
        for team in (1, 2)
        for label, fields in cases.items()
    }
    timings: dict[str, float] = {}
    mutations: list[str] = []

    def execute(operation: str, sql: str, params: tuple[object, ...]) -> None:
        confirmed = writer.count if writer else 0
        started = perf_counter()
        try:
            with closing(connection.cursor()) as cursor:
                cursor.execute(sql, params)
                cursor.fetchall()
                if connect and operation not in {"seed", "team_purge"} and cursor.query_id:
                    mutations.append(cursor.query_id)
        except Exception as error:
            error.add_note(f"Deletion probe failed during {operation} after {perf_counter() - started:.3f}s")
            raise
        _verify_rows(connection, table, operation, expected.values(), writer, confirmed)
        timings[operation] = perf_counter() - started

    appends = concurrent_appends(connect, table) if connect else nullcontext()
    with appends as writer:

        def delete(operation: str, predicate: str, params: tuple[object, ...], labels: tuple[str, ...]) -> None:
            for label in labels:
                del expected[1, label]
            execute(operation, f"DELETE FROM {table} WHERE team_id = ? AND {predicate}", (1, *params))

        placeholders = ", ".join("(?, ?, ?, ?, ?, ?, ?, ?, ?)" for _ in expected)
        execute(
            "seed",
            f"INSERT INTO {table} ({_COLUMNS}) VALUES {placeholders}",
            tuple(value for row in expected.values() for value in row),
        )
        delete(
            "adhoc_uuid",
            "uuid = ? AND (inserted_at IS NULL OR inserted_at <= ?)",
            ("queued", cutoff),
            ("queued_old", "queued_equal", "queued_null"),
        )
        delete("direct_uuid", "uuid = ?", ("direct",), ("direct_old", "direct_new"))
        delete(
            "person",
            'person_id = ? AND "timestamp" <= ? AND (inserted_at IS NULL OR inserted_at <= ?)',
            ("reused", cutoff, cutoff),
            ("person_old", "person_equal", "person_null"),
        )
        window = '"timestamp" >= ? AND "timestamp" < ?'
        delete("named_events", f"event = ? AND {window}", ("view", start, middle), ("named_start", "named_inside"))
        delete("all_events", window, (middle, end), ("all_start", "all_other"))

        for label in ("rewrite_old", "rewrite_null"):
            expected[1, label] = (
                *expected[1, label][:-2],
                '{"keep":2,"$set":{"keep":4},"$set_once":{"keep":6}}',
                '{"keep":8}',
            )
        execute(
            "property_rewrite",
            f"""UPDATE {table}
                SET properties = replace(properties, ?, ?), person_properties = replace(person_properties, ?, ?)
                WHERE team_id = ? AND event = ? AND (inserted_at IS NULL OR inserted_at < ?)""",
            ('"remove":1,', "", '"remove":7,', "", 1, "edit", cutoff),
        )
        delete("retention", '"timestamp" < ?', (retention,), ("expired",))
    if writer:
        _verify_rows(connection, table, "after writer stopped", expected.values(), writer, writer.count)
        writer.require_overlap(connection, mutations)
    expected = {key: row for key, row in expected.items() if key[0] == 2}
    execute("team_purge", f"DELETE FROM {table} WHERE team_id = ?", (1,))
    if writer:
        return {"seconds": timings, "verified_appends": writer.count, "overlap_evidence": "query_tasks_only"}
    return {"seconds": timings}
