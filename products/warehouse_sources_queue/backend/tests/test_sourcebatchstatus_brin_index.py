import json
import importlib
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest

import psycopg

from products.warehouse_sources_queue.backend.testing import get_test_database_url

# The shared test DDL is unpartitioned, so these tests build the 0001 layout in their own schema
# and apply the real migration to it.
_migration = importlib.import_module(
    "products.warehouse_sources_queue.backend.migrations.0015_sourcebatchstatus_created_at_brin_idx"
)
INDEX_NAME = _migration.INDEX_NAME

SCHEMA = "sbs_brin_test"
ROWS_PER_PARTITION = 200_000

TAIL_COLUMNS = "id, batch_id, job_state, attempt, created_at"
BOUNDED_TAIL_SQL = (
    f"SELECT {TAIL_COLUMNS} FROM sourcebatchstatus "
    "WHERE created_at > now() - interval '30 seconds' AND created_at <= now() ORDER BY created_at"
)
UNBOUNDED_TAIL_SQL = (
    f"SELECT {TAIL_COLUMNS} FROM sourcebatchstatus WHERE created_at > now() - interval '30 seconds' ORDER BY created_at"
)
CURSOR_TAIL_SQL = (
    f"SELECT {TAIL_COLUMNS} FROM sourcebatchstatus "
    "WHERE created_at > %(cursor)s::timestamptz - interval '30 seconds' AND created_at <= now() "
    "ORDER BY created_at"
)
# The same query as a poll at poll_time would run it. The fixture's now() is hours past the partition
# boundary, so only this form can show a poller that keeps up as the overlap crosses midnight.
POLL_AT_TAIL_SQL = CURSOR_TAIL_SQL.replace("now()", "%(poll_time)s::timestamptz")


class _SchemaEditor:
    def __init__(self, connection: psycopg.Connection[Any]) -> None:
        self.connection = connection

    def execute(self, sql: str, params: Any = None) -> None:
        self.connection.execute(sql, params)


def _create_partition(conn: psycopg.Connection[Any], name: str, start: datetime, end: datetime) -> None:
    conn.execute(
        f"CREATE TABLE {name} PARTITION OF sourcebatchstatus FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
    )


def _seed(conn: psycopg.Connection[Any], start: datetime, end: datetime) -> None:
    # Inserted in created_at order, as the queue writes them.
    conn.execute(
        """
        INSERT INTO sourcebatchstatus (batch_id, job_state, attempt, created_at)
        SELECT gen_random_uuid(), 'executing', 0, %(start)s + (%(end)s - %(start)s) * g / %(n)s
        FROM generate_series(0, %(n)s - 1) g
        ORDER BY g
        """,
        {"start": start, "end": end, "n": ROWS_PER_PARTITION},
    )


def _attached_children(conn: psycopg.Connection[Any]) -> dict[str, list[str] | None]:
    rows = conn.execute(
        """
        SELECT t.relname, c.reloptions
        FROM pg_inherits pi
        JOIN pg_index ci ON ci.indexrelid = pi.inhrelid
        JOIN pg_class c ON c.oid = ci.indexrelid
        JOIN pg_class t ON t.oid = ci.indrelid
        JOIN pg_am am ON am.oid = c.relam
        WHERE pi.inhparent = %s::regclass AND am.amname = 'brin'
        """,
        [INDEX_NAME],
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def _partitions(conn: psycopg.Connection[Any]) -> set[str]:
    rows = conn.execute(
        "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
        "WHERE i.inhparent = 'sourcebatchstatus'::regclass"
    ).fetchall()
    return {row[0] for row in rows}


def _parent_index_valid(conn: psycopg.Connection[Any]) -> bool:
    row = conn.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = %s::regclass", [INDEX_NAME]).fetchone()
    return bool(row and row[0])


def _scans(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    if "Relation Name" in plan:
        yield plan
    for child in plan.get("Plans", []):
        yield from _scans(child)


def _scanned_partitions(conn: psycopg.Connection[Any], sql: str, params: dict[str, Any] | None = None) -> dict:
    raw = conn.execute(f"EXPLAIN (FORMAT JSON) {sql}", params).fetchone()
    assert raw is not None
    plan = raw[0] if isinstance(raw[0], list) else json.loads(raw[0])
    return {scan["Relation Name"]: scan for scan in _scans(plan[0]["Plan"])}


def _uses_brin(scan: dict[str, Any]) -> bool:
    index_scans = [child for child in scan.get("Plans", []) if child["Node Type"] == "Bitmap Index Scan"]
    return scan["Node Type"] == "Bitmap Heap Scan" and any(
        child["Index Name"].endswith(INDEX_NAME) for child in index_scans
    )


@pytest.fixture(scope="module")
def layout(django_db_setup: None) -> Iterator[dict[str, Any]]:
    with psycopg.Connection.connect(get_test_database_url(), autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.execute(f"CREATE SCHEMA {SCHEMA}")
        conn.execute(f"SET search_path TO {SCHEMA}, pg_catalog")
        conn.execute("""
            CREATE TABLE sourcebatchstatus (
                id UUID NOT NULL DEFAULT gen_random_uuid(),
                batch_id UUID NOT NULL,
                job_state VARCHAR(32) NOT NULL,
                attempt SMALLINT NOT NULL DEFAULT 0,
                exec_time TIMESTAMPTZ,
                error_response JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (id, created_at)
            ) PARTITION BY RANGE (created_at)
        """)
        conn.execute(
            "CREATE INDEX sbs_batch_id_desc_state_idx "
            "ON sourcebatchstatus (batch_id, created_at DESC, id DESC, job_state)"
        )
        conn.execute("CREATE TABLE sourcebatchstatus_default PARTITION OF sourcebatchstatus DEFAULT")

        # Partitions are a day wide, as in production, but the boundary sits six hours before now,
        # so `now() - 30 seconds` never crosses it whenever the suite runs.
        now = conn.execute("SELECT date_trunc('second', now())").fetchone()[0]  # type: ignore[index]
        boundary = now - timedelta(hours=6)
        day = timedelta(days=1)
        _create_partition(conn, "sourcebatchstatus_previous", boundary - day, boundary)
        _create_partition(conn, "sourcebatchstatus_current", boundary, boundary + day)
        _create_partition(conn, "sourcebatchstatus_next", boundary + day, boundary + 2 * day)
        _seed(conn, boundary - day, boundary)
        _seed(conn, boundary, now)

        _migration._forward(None, _SchemaEditor(conn))
        conn.execute("ANALYZE sourcebatchstatus")

        yield {"conn": conn, "boundary": boundary}

        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")


@pytest.mark.django_db(transaction=True)
class TestSourceBatchStatusBrinMigration:
    def test_every_partition_carries_an_attached_autosummarized_brin_index(self, layout):
        conn = layout["conn"]

        children = _attached_children(conn)

        assert set(children) == _partitions(conn)
        assert all("autosummarize=on" in (options or []) for options in children.values())
        assert _parent_index_valid(conn)

    def test_a_partition_created_after_the_migration_gets_the_index(self, layout):
        conn = layout["conn"]
        start = layout["boundary"] + timedelta(days=2)

        _create_partition(conn, "sourcebatchstatus_later", start, start + timedelta(days=1))
        try:
            assert "autosummarize=on" in (_attached_children(conn)["sourcebatchstatus_later"] or [])
        finally:
            conn.execute("DROP TABLE sourcebatchstatus_later")

    @pytest.mark.parametrize("leftover", ["valid_unattached", "invalid_from_failed_concurrent_build"])
    def test_rerun_after_a_partial_build_repairs_the_leftover_and_is_idempotent(self, layout, leftover):
        conn = layout["conn"]
        editor = _SchemaEditor(conn)
        leftover_name = f"sourcebatchstatus_next_{INDEX_NAME}"
        next_day = layout["boundary"] + timedelta(days=1, seconds=1)

        _migration._reverse(None, editor)
        if leftover == "valid_unattached":
            conn.execute(f'CREATE INDEX "{leftover_name}" ON sourcebatchstatus_next {_migration._INDEX_DEFINITION}')
        else:
            # A CONCURRENTLY build that fails leaves its index behind as invalid, under the same name.
            conn.execute(
                "INSERT INTO sourcebatchstatus (batch_id, job_state, created_at) "
                "VALUES (gen_random_uuid(), 'executing', %(at)s), (gen_random_uuid(), 'executing', %(at)s)",
                {"at": next_day},
            )
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(
                    f'CREATE UNIQUE INDEX CONCURRENTLY "{leftover_name}" ON sourcebatchstatus_next (job_state)'
                )
            assert not _migration._index_valid(editor, leftover_name)
        try:
            _migration._forward(None, editor)
            _migration._forward(None, editor)
        finally:
            conn.execute("DELETE FROM sourcebatchstatus_next")

        assert set(_attached_children(conn)) == _partitions(conn)
        assert _migration._index_valid(editor, leftover_name)
        assert _parent_index_valid(conn)


@pytest.mark.django_db(transaction=True)
class TestTailQueryPlan:
    @pytest.mark.parametrize(
        "cursor_offset, expected",
        [
            pytest.param(timedelta(hours=3), {"sourcebatchstatus_current"}, id="cursor_mid_partition"),
            pytest.param(
                timedelta(seconds=10),
                {"sourcebatchstatus_previous", "sourcebatchstatus_current"},
                id="overlap_crosses_boundary",
            ),
            pytest.param(timedelta(seconds=30), {"sourcebatchstatus_current"}, id="overlap_ends_exactly_at_boundary"),
        ],
    )
    def test_steady_tail_prunes_to_the_cursor_partitions_and_reads_them_through_brin(
        self, layout, cursor_offset, expected
    ):
        cursor = layout["boundary"] + cursor_offset
        params = {"cursor": cursor, "poll_time": cursor + timedelta(seconds=5)}
        scans = _scanned_partitions(layout["conn"], POLL_AT_TAIL_SQL, params)

        assert set(scans) == expected
        assert all(_uses_brin(scan) for scan in scans.values())

    def test_tail_bounded_by_now_reads_only_the_current_partition_through_brin(self, layout):
        scans = _scanned_partitions(layout["conn"], BOUNDED_TAIL_SQL)

        assert set(scans) == {"sourcebatchstatus_current"}
        assert _uses_brin(scans["sourcebatchstatus_current"])

    @pytest.mark.parametrize(
        "cursor_offset, expected",
        [
            pytest.param(
                -timedelta(hours=3),
                {"sourcebatchstatus_previous", "sourcebatchstatus_current"},
                id="cursor_in_previous_partition",
            ),
            pytest.param(
                -timedelta(days=1, hours=1),
                {"sourcebatchstatus_default", "sourcebatchstatus_previous", "sourcebatchstatus_current"},
                id="cursor_before_the_oldest_partition",
            ),
        ],
    )
    def test_stale_cursor_keeps_every_partition_up_to_now(self, layout, cursor_offset, expected):
        scans = _scanned_partitions(layout["conn"], CURSOR_TAIL_SQL, {"cursor": layout["boundary"] + cursor_offset})

        assert set(scans) == expected

    def test_without_an_upper_bound_the_default_and_future_partitions_stay_in_the_plan(self, layout):
        scans = _scanned_partitions(layout["conn"], UNBOUNDED_TAIL_SQL)

        assert _uses_brin(scans["sourcebatchstatus_current"])
        assert "sourcebatchstatus_previous" not in scans
        assert {"sourcebatchstatus_next", "sourcebatchstatus_default"} <= set(scans)
