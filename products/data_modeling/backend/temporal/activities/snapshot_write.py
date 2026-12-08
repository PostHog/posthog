"""The history half of a `snapshot` model with `strategy: check`.

The run first rebuilds the model's own table from the whole query, as a `table` model does. That
table is the current state, one row per key, and it is also the staged input here: each key bucket
of it goes through deltalite's `history_upsert`, then `close_missing_keys` ends the versions whose
key the query no longer returns. Each call commits once, and a retried bucket re-reads versions it
already wrote with the same run sequence, so it makes no commit.
"""

import json
import math
import struct
import hashlib
from collections.abc import Callable
from typing import Any

from django.conf import settings

import pyarrow as pa
import deltalake
import pyarrow.compute as pc

from posthog.dataclasses import frozen
from posthog.temporal.common.errors import NonReportableError

from products.data_modeling.backend.logic.snapshot import RESERVED_COLUMN_PREFIX, SnapshotRun

VALID_FROM = "_ph_valid_from"
VALID_TO = "_ph_valid_to"
HISTORY_PARTITION = "_ph_history_partition"
RUN_SEQUENCE = "_ph_run_sequence"
VERSION_ID = "_ph_version_id"
HISTORY_COLUMNS = frozenset({VALID_FROM, VALID_TO, HISTORY_PARTITION, RUN_SEQUENCE, VERSION_ID})
CURRENT_PARTITION = "current"
HISTORY_TIMESTAMP = pa.timestamp("us", tz="UTC")
# One bucket's rows are held in memory for its `history_upsert` call.
BUCKET_TARGET_BYTES = 256 * 1024 * 1024


class SnapshotContractError(NonReportableError):
    pass


class SnapshotEmptyResultError(NonReportableError):
    pass


class SnapshotSchemaChangeError(NonReportableError):
    pass


class SnapshotHistoryUnreadableError(Exception):
    """Retryable: the table may be readable on the next attempt. Never a reason to start a new history."""


@frozen
class SnapshotWriteStats:
    added: int = 0
    changed: int = 0
    removed: int = 0
    unchanged: int = 0
    buckets: int = 0

    def plus(self, upserted: Any, closed: Any) -> "SnapshotWriteStats":
        return SnapshotWriteStats(
            added=self.added + upserted.versions_opened - upserted.versions_closed,
            changed=self.changed + upserted.versions_closed,
            removed=self.removed + closed.rows_closed,
            unchanged=self.unchanged + upserted.rows_unchanged,
            buckets=self.buckets + 1,
        )


def assert_snapshot_contract(batch: pa.RecordBatch, unique_key: tuple[str, ...]) -> None:
    """Checked on every batch before it is written. Duplicate keys are left to `UniqueKeyTracker`."""
    reserved = [name for name in batch.schema.names if name.startswith(RESERVED_COLUMN_PREFIX)]
    if reserved:
        raise SnapshotContractError(
            f"The query returns {', '.join(reserved)}. Column names that start with {RESERVED_COLUMN_PREFIX} "
            f"are reserved for the history table. Rename them."
        )
    missing = [column for column in unique_key if column not in batch.schema.names]
    if missing:
        raise SnapshotContractError(
            f"Unique key column(s) {', '.join(missing)} are not in the query's output. "
            f"Update the snapshot settings to match the query's columns."
        )
    for column in unique_key:
        null_count = batch.column(column).null_count
        if null_count:
            raise SnapshotContractError(
                f'Unique key column "{column}" is null in {null_count} row(s). A row without a key has no '
                f"history to track. Wrap it in coalesce() to give it a fallback value."
            )


def history_schema(current: pa.Schema) -> pa.Schema:
    return pa.schema(
        [
            *current,
            pa.field(VALID_FROM, HISTORY_TIMESTAMP),
            pa.field(VALID_TO, HISTORY_TIMESTAMP),
            pa.field(RUN_SEQUENCE, pa.int64()),
            pa.field(VERSION_ID, pa.string()),
            pa.field(HISTORY_PARTITION, pa.string(), nullable=False),
        ]
    )


def open_history(history_table_uri: str, storage_options: dict[str, str]) -> Any:
    """Open a recorded history table. Any failure fails the run: a history that cannot be read must
    never look like a model without one, or the next write would start it over from empty."""
    import deltalite

    try:
        return deltalite.DeltaLiteTable.open(history_table_uri, storage_options)
    except Exception as err:
        raise SnapshotHistoryUnreadableError(
            "The model's history table could not be read. The run stopped without changing it and will retry."
        ) from err


def create_history(history_table_uri: str, current: pa.Schema, storage_options: dict[str, str]) -> None:
    """Create the history table of a first build. A retry of the same job finds it and keeps it."""
    deltalake.DeltaTable.create(
        history_table_uri,
        schema=history_schema(current),
        mode="ignore",
        partition_by=[HISTORY_PARTITION],
        storage_options=storage_options,
    )


def current_schema(table_uri: str, storage_options: dict[str, str]) -> pa.Schema:
    table = deltalake.DeltaTable(table_uri, storage_options=storage_options)
    return pa.schema(table.schema().to_arrow())  # type: ignore[arg-type]


def added_columns(history: pa.Schema, current: pa.Schema) -> list[str]:
    """Refuse a removed or retyped column: the versions already recorded can't be changed to match."""
    stored = {field.name: field.type for field in history if field.name not in HISTORY_COLUMNS}
    source = {field.name: field.type for field in current}
    removed = sorted(stored.keys() - source.keys())
    retyped = sorted(name for name in stored.keys() & source.keys() if stored[name] != source[name])
    if removed or retyped:
        changes = [*(f"{name} was removed" for name in removed), *(f"{name} changed type" for name in retyped)]
        raise SnapshotSchemaChangeError(
            f"The query's output no longer matches the recorded history: {', '.join(changes)}. "
            f"Restore the column, or save the model with confirm_history_reset to delete the history and start over."
        )
    return [name for name in current.names if name not in stored]


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def fill_added_columns(
    history_table_uri: str, dataset: Any, unique_key: tuple[str, ...], added: list[str], storage_options: dict[str, str]
) -> None:
    """Add new query columns to the history and fill them into open versions, without opening new ones.

    One merge commit adds and fills, so a retry after it sees no added column, and a retry before it
    starts over. Closed versions keep a null: the source can't say what the column held back then.
    """
    source = dataset.to_table(columns=[*unique_key, *added])
    matches = " AND ".join(f"t.{_quoted(name)} = s.{_quoted(name)}" for name in unique_key)
    predicate = f'{matches} AND t."{HISTORY_PARTITION}" = \'{CURRENT_PARTITION}\' AND t."{VALID_TO}" IS NULL'
    history = deltalake.DeltaTable(history_table_uri, storage_options=storage_options)
    (
        history.merge(source, predicate, source_alias="s", target_alias="t", merge_schema=True)
        .when_matched_update({_quoted(name): f"s.{_quoted(name)}" for name in added})
        .execute()
    )


def version_ids(keys: pa.Table, sequence: int) -> pa.Array:
    """A version's id is the hash of its key and the run that opened it, so a retry writes the same ids."""
    columns = [keys.column(name).to_pylist() for name in keys.column_names]
    return pa.array(
        [hashlib.sha256(f"{_encoded_key(row)}|{sequence}".encode()).hexdigest()[:32] for row in zip(*columns)],
        pa.string(),
    )


def _encoded_key(row: tuple[Any, ...]) -> str:
    values = [struct.pack(">d", value).hex() if isinstance(value, float) else value for value in row]
    return json.dumps(values, default=str, ensure_ascii=False, separators=(",", ":"))


def write_history(
    table_uri: str,
    history_table_uri: str,
    unique_key: tuple[str, ...],
    run: SnapshotRun,
    storage_options: dict[str, str],
    *,
    commit_metadata: dict[str, str],
    keep_lock: Callable[[], None],
) -> SnapshotWriteStats:
    """``keep_lock`` renews the run's lock, or raises when the run lost it. It runs before every bucket
    and after the last, so a write that outlived its attempt stops before its next commit."""
    current = deltalake.DeltaTable(table_uri, storage_options=storage_options)
    dataset = current.to_pyarrow_dataset()
    history = open_history(history_table_uri, storage_options)
    added = added_columns(history.schema_arrow(), dataset.schema)
    if added:
        fill_added_columns(history_table_uri, dataset, unique_key, added, storage_options)
        history = open_history(history_table_uri, storage_options)

    size = pc.sum(pa.table(current.get_add_actions(flatten=True)).column("size_bytes")).as_py() or 0
    n_buckets = max(1, math.ceil(size / BUCKET_TARGET_BYTES))
    value_columns = [name for name in dataset.schema.names if name not in unique_key]
    max_row_group_bytes = settings.DATA_WAREHOUSE_DELTALITE_MAX_ROW_GROUP_BYTES or None
    stats = SnapshotWriteStats()
    for bucket in range(n_buckets):
        keep_lock()
        rows = _bucket_rows(history, dataset, unique_key, bucket, n_buckets)
        keys = rows.select(list(unique_key))
        upserted = history.history_upsert(
            _stamped(rows, keys, run),
            list(unique_key),
            RUN_SEQUENCE,
            VALID_FROM,
            VALID_TO,
            HISTORY_PARTITION,
            CURRENT_PARTITION,
            RUN_SEQUENCE,
            commit_metadata=commit_metadata,
            max_row_group_bytes=max_row_group_bytes,
            skip_unchanged=value_columns,
        )
        closed = history.close_missing_keys(
            keys,
            list(unique_key),
            VALID_FROM,
            VALID_TO,
            HISTORY_PARTITION,
            CURRENT_PARTITION,
            run.started_at,
            bucket=bucket if n_buckets > 1 else None,
            n_buckets=n_buckets if n_buckets > 1 else None,
            commit_metadata=commit_metadata,
            max_row_group_bytes=max_row_group_bytes,
        )
        stats = stats.plus(upserted, closed)
    keep_lock()
    return stats


def _bucket_rows(history: Any, dataset: Any, unique_key: tuple[str, ...], bucket: int, n_buckets: int) -> pa.Table:
    if n_buckets == 1:
        return dataset.to_table()
    parts = [
        batch.filter(pc.equal(history.key_buckets(batch, list(unique_key), n_buckets), pa.scalar(bucket, pa.uint32())))
        for batch in dataset.to_batches()
    ]
    return pa.Table.from_batches(parts, schema=dataset.schema)


def _stamped(rows: pa.Table, keys: pa.Table, run: SnapshotRun) -> pa.Table:
    return (
        rows.append_column(VALID_FROM, pa.array([run.started_at] * rows.num_rows, HISTORY_TIMESTAMP))
        .append_column(RUN_SEQUENCE, pa.array([run.sequence] * rows.num_rows, pa.int64()))
        .append_column(VERSION_ID, version_ids(keys, run.sequence))
    )
