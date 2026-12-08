from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from unittest.mock import patch

import pyarrow as pa
import deltalake

from products.data_modeling.backend.facade.contracts import SnapshotRunConflictError
from products.data_modeling.backend.logic.snapshot import SnapshotRun
from products.data_modeling.backend.temporal.activities.snapshot_write import (
    VALID_FROM,
    VALID_TO,
    VERSION_ID,
    SnapshotContractError,
    SnapshotHistoryUnreadableError,
    SnapshotSchemaChangeError,
    SnapshotWriteStats,
    assert_snapshot_contract,
    create_history,
    current_schema,
    write_history,
)

PLAN_FIELDS: list[pa.Field] = [pa.field("id", pa.int64()), pa.field("plan", pa.string())]
_MODULE = "products.data_modeling.backend.temporal.activities.snapshot_write"
T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _run(sequence: int) -> SnapshotRun:
    return SnapshotRun(
        job_id=f"job-{sequence}", sequence=sequence, started_at=T0 + timedelta(days=sequence), history_table_uri=None
    )


class _Snapshot:
    def __init__(self, root: Path) -> None:
        self.table_uri = str(root / "current")
        self.history_uri = str(root / "history")

    def run(
        self,
        sequence: int,
        rows: list[dict],
        schema: pa.Schema | None = None,
        keep_lock: Callable[[], None] = lambda: None,
    ) -> SnapshotWriteStats:
        data = pa.Table.from_pylist(rows, schema=schema or pa.schema(PLAN_FIELDS))
        deltalake.write_deltalake(self.table_uri, data, mode="overwrite", schema_mode="overwrite")
        create_history(self.history_uri, current_schema(self.table_uri, {}), {})
        return write_history(
            self.table_uri, self.history_uri, ("id",), _run(sequence), {}, commit_metadata={}, keep_lock=keep_lock
        )

    def versions(self) -> list[tuple]:
        table = (
            deltalake.DeltaTable(self.history_uri)
            .to_pyarrow_table()
            .sort_by([("id", "ascending"), (VALID_FROM, "ascending")])
        )
        return [
            (row["id"], row["plan"], row[VALID_FROM].day, row[VALID_TO].day if row[VALID_TO] else None)
            for row in table.to_pylist()
        ]


@pytest.fixture
def snapshot(tmp_path: Path) -> _Snapshot:
    return _Snapshot(tmp_path)


def test_runs_record_added_changed_removed_and_unchanged_keys(snapshot: _Snapshot) -> None:
    first = snapshot.run(1, [{"id": 1, "plan": "free"}, {"id": 2, "plan": "free"}, {"id": 3, "plan": "paid"}])
    second = snapshot.run(2, [{"id": 1, "plan": "free"}, {"id": 2, "plan": "paid"}, {"id": 4, "plan": "free"}])
    back = snapshot.run(3, [{"id": 1, "plan": "free"}, {"id": 2, "plan": "paid"}, {"id": 3, "plan": "paid"}])

    assert (first.added, first.changed, first.removed, first.unchanged) == (3, 0, 0, 0)
    assert (second.added, second.changed, second.removed, second.unchanged) == (1, 1, 1, 1)
    assert (back.added, back.changed, back.removed, back.unchanged) == (1, 0, 1, 2)
    assert snapshot.versions() == [
        (1, "free", 2, None),
        (2, "free", 2, 3),
        (2, "paid", 3, None),
        (3, "paid", 2, 3),
        (3, "paid", 4, None),
        (4, "free", 3, 4),
    ]


def test_a_retried_run_writes_nothing_new_and_keeps_its_version_ids(snapshot: _Snapshot) -> None:
    snapshot.run(1, [{"id": 1, "plan": "free"}])
    snapshot.run(2, [{"id": 1, "plan": "paid"}, {"id": 2, "plan": "free"}])
    ids = deltalake.DeltaTable(snapshot.history_uri).to_pyarrow_table().column(VERSION_ID).to_pylist()
    version = deltalake.DeltaTable(snapshot.history_uri).version()

    retry = snapshot.run(2, [{"id": 1, "plan": "paid"}, {"id": 2, "plan": "free"}])

    assert (retry.added, retry.changed, retry.removed) == (0, 0, 0)
    assert deltalake.DeltaTable(snapshot.history_uri).version() == version
    retried_ids = deltalake.DeltaTable(snapshot.history_uri).to_pyarrow_table().column(VERSION_ID).to_pylist()
    assert sorted(map(str, retried_ids)) == sorted(map(str, ids))


def test_buckets_split_the_write_and_give_the_same_history(snapshot: _Snapshot, tmp_path: Path) -> None:
    rows = [{"id": i, "plan": "free"} for i in range(50)]
    changed = [{"id": i, "plan": "paid" if i % 2 else "free"} for i in range(10, 60)]
    whole = _Snapshot(tmp_path / "whole")
    whole.run(1, rows)
    whole_stats = whole.run(2, changed)

    with patch(f"{_MODULE}.BUCKET_TARGET_BYTES", 1):
        snapshot.run(1, rows)
        split_stats = snapshot.run(2, changed)

    assert split_stats.buckets > 1
    assert (
        (split_stats.added, split_stats.changed, split_stats.removed)
        == (
            whole_stats.added,
            whole_stats.changed,
            whole_stats.removed,
        )
        == (10, 20, 10)
    )
    assert snapshot.versions() == whole.versions()


def test_a_write_that_lost_its_lock_stops_before_the_next_bucket(snapshot: _Snapshot) -> None:
    checks: list[int] = []

    def keep_lock() -> None:
        checks.append(len(checks))
        if len(checks) > 1:
            raise SnapshotRunConflictError("another run took the model")

    with patch(f"{_MODULE}.BUCKET_TARGET_BYTES", 1):
        snapshot.run(1, [{"id": i, "plan": "free"} for i in range(50)])
        before = deltalake.DeltaTable(snapshot.history_uri).version()
        with pytest.raises(SnapshotRunConflictError):
            snapshot.run(2, [{"id": i, "plan": "paid"} for i in range(50)], keep_lock=keep_lock)

    # One bucket's history_upsert and close_missing_keys at most.
    assert deltalake.DeltaTable(snapshot.history_uri).version() - before <= 2
    assert len(checks) == 2


def test_an_unreadable_history_fails_instead_of_starting_over(snapshot: _Snapshot) -> None:
    snapshot.run(1, [{"id": 1, "plan": "free"}])
    deltalake.write_deltalake(snapshot.table_uri, pa.table({"id": [1], "plan": ["paid"]}), mode="overwrite")

    with patch("deltalite.DeltaLiteTable.open", side_effect=OSError("connection reset")):
        with pytest.raises(SnapshotHistoryUnreadableError):
            write_history(
                snapshot.table_uri,
                snapshot.history_uri,
                ("id",),
                _run(2),
                {},
                commit_metadata={},
                keep_lock=lambda: None,
            )

    assert snapshot.versions() == [(1, "free", 2, None)]


@pytest.mark.parametrize(
    "row,match",
    [
        pytest.param({"id": 1}, "plan was removed", id="removed"),
        pytest.param({"id": 1, "plan": 1}, "plan changed type", id="retyped"),
    ],
)
def test_a_changed_output_is_refused_before_any_write(snapshot: _Snapshot, row: dict, match: str) -> None:
    snapshot.run(1, [{"id": 1, "plan": "free"}])
    version = deltalake.DeltaTable(snapshot.history_uri).version()
    deltalake.write_deltalake(
        snapshot.table_uri, pa.Table.from_pylist([row]), mode="overwrite", schema_mode="overwrite"
    )

    with pytest.raises(SnapshotSchemaChangeError, match=match):
        write_history(
            snapshot.table_uri, snapshot.history_uri, ("id",), _run(2), {}, commit_metadata={}, keep_lock=lambda: None
        )

    assert deltalake.DeltaTable(snapshot.history_uri).version() == version


@pytest.mark.parametrize(
    "batch,match",
    [
        pytest.param(pa.record_batch({"id": [1], "_ph_valid_to": [1]}), "reserved", id="reserved_column"),
        pytest.param(pa.record_batch({"other": [1]}), "not in the query's output", id="missing_key"),
        pytest.param(pa.record_batch({"id": pa.array([1, None], pa.int64())}), "null in 1 row", id="null_key"),
    ],
)
def test_contract_refuses_batches_that_cannot_have_a_history(batch: pa.RecordBatch, match: str) -> None:
    with pytest.raises(SnapshotContractError, match=match):
        assert_snapshot_contract(batch, ("id",))


@pytest.mark.parametrize("column", ["seats", 'seat "count"'])
def test_an_added_column_fills_open_versions_without_new_ones(snapshot: _Snapshot, column: str) -> None:
    snapshot.run(1, [{"id": 1, "plan": "free"}, {"id": 2, "plan": "free"}])
    snapshot.run(2, [{"id": 1, "plan": "paid"}, {"id": 2, "plan": "free"}])
    seats = pa.schema([*PLAN_FIELDS, pa.field(column, pa.int64())])

    stats = snapshot.run(3, [{"id": 1, "plan": "paid", column: 5}, {"id": 2, "plan": "free", column: 1}], seats)

    assert (stats.added, stats.changed, stats.removed, stats.unchanged) == (0, 0, 0, 2)
    rows = (
        deltalake.DeltaTable(snapshot.history_uri)
        .to_pyarrow_table()
        .sort_by([("id", "ascending"), (VALID_FROM, "ascending")])
    )
    assert [(row["id"], row["plan"], row[column]) for row in rows.to_pylist()] == [
        (1, "free", None),
        (1, "paid", 5),
        (2, "free", 1),
    ]
