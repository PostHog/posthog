"""
Postgres-backed batch producer for warehouse source loading.

Drop-in replacement for KafkaBatchProducer: each send_batch_notification
inserts a row into the Postgres batch queue. flush() is a no-op because
inserts are durable on commit — no async delivery pipeline to drain.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Optional

from django.conf import settings

import psycopg
import structlog
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.backend.sink_runs import RunSink
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    ReplaceScopeRef,
    SyncTypeLiteral,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import BatchWriteResult
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import (
    PartitionFormat,
    PartitionMode,
)
from products.warehouse_sources.backend.temporal.data_imports.util import (
    PostHogInternalDatabaseError,
    is_transient_internal_db_error,
)
from products.warehouse_sources_queue.backend.core.jobs_db import BATCH_TABLE, LOADED_PREFIX_CURSOR_KEY, BatchQueue

logger = structlog.get_logger(__name__)

# PgBouncer occasionally closes a just-opened connection under load or failover ("server
# closed the connection unexpectedly"). A short local retry clears it without failing the
# whole Temporal activity attempt, which would re-run the entire pipeline setup for what is
# usually a one-off blip.
_CONNECT_MAX_ATTEMPTS = 3
_CONNECT_RETRY_BACKOFF_SECONDS = 0.5

_INSERT_COLUMNS = (
    "team_id",
    "schema_id",
    "source_id",
    "job_id",
    "run_uuid",
    "batch_index",
    "s3_path",
    "row_count",
    "byte_size",
    "is_final_batch",
    "total_batches",
    "total_rows",
    "sync_type",
    "cumulative_row_count",
    "resource_name",
    "is_resume",
    "is_first_ever_sync",
    "metadata",
    "destination_ids",
)


def _connect_with_retry(database_url: str) -> psycopg.Connection:
    for _ in range(_CONNECT_MAX_ATTEMPTS - 1):
        try:
            return _connect(database_url)
        except psycopg.OperationalError:
            time.sleep(_CONNECT_RETRY_BACKOFF_SECONDS)
    return _connect(database_url)


def _connect(database_url: str) -> psycopg.Connection:
    conn = psycopg.Connection.connect(database_url, autocommit=True)
    # The queue DB sits behind a transaction pooler, which can hand consecutive statements on
    # the same client connection to different backends. psycopg's default prepare_threshold
    # server-prepares a statement after 5 identical executions (every batch here runs the same
    # INSERT), and a later Bind against that name can land on a backend that never saw the
    # Parse, raising "unable to bind ... cannot get parse message". Mirrors the same setting in
    # jobs_db.py's ConnectionPool and batch_consumer.py's _connect_once.
    conn.prepare_threshold = None
    return conn


@contextmanager
def _queue_db_errors() -> Iterator[None]:
    # The queue lives in PostHog's own database, but a raw psycopg error from it reads exactly like
    # one from a customer's Postgres source. The source's non-retryable errors would then match it
    # and disable a healthy schema, telling the customer to fix a database that is working.
    try:
        yield
    except psycopg.Error as e:
        if is_transient_internal_db_error(e):
            raise PostHogInternalDatabaseError("Failed to reach PostHog's sync queue database") from e
        raise


class PostgresProducer:
    """Writes batch rows directly into the Postgres queue on each send call."""

    def __init__(
        self,
        database_url: str,
        team_id: int,
        job_id: str,
        schema_id: str,
        source_id: str,
        resource_name: str,
        sync_type: SyncTypeLiteral,
        run_uuid: str,
        logger: FilteringBoundLogger,
        primary_keys: list[str] | None = None,
        is_resume: bool = False,
        partition_count: int | None = None,
        partition_size: int | None = None,
        partition_keys: list[str] | None = None,
        partition_format: PartitionFormat | None = None,
        partition_mode: PartitionMode | None = None,
        is_first_ever_sync: bool = False,
        cdc_write_mode: str | None = None,
        cdc_table_mode: str | None = None,
        workflow_id: str | None = None,
        workflow_run_id: str | None = None,
        destination_ids: list[str] | None = None,
        external_destination_ids: list[str] | None = None,
        continued_job_ids: list[str] | None = None,
        run_sinks: list[RunSink] | None = None,
    ) -> None:
        self._team_id = team_id
        self._job_id = job_id
        self._schema_id = schema_id
        self._source_id = source_id
        self._resource_name = resource_name
        self._sync_type = sync_type
        self._run_uuid = run_uuid
        self._primary_keys = primary_keys
        self._is_resume = is_resume
        self._logger = logger
        self._partition_count = partition_count
        self._partition_size = partition_size
        self._partition_keys = partition_keys
        self._partition_format = partition_format
        self._partition_mode = partition_mode
        self._is_first_ever_sync = is_first_ever_sync
        self._cdc_write_mode = cdc_write_mode
        self._cdc_table_mode = cdc_table_mode
        self._workflow_id = workflow_id
        self._workflow_run_id = workflow_run_id
        self._destination_ids: list[str] = list(destination_ids or [])
        # Kept beside the whole set rather than derived from it: telling the warehouse from
        # an external destination needs the destination rows, and the consumer reads this
        # once per batch while deciding what may share a write.
        self._external_destination_ids: list[str] | None = (
            None if external_destination_ids is None else list(external_destination_ids)
        )

        self._replace_scope: ReplaceScopeRef | None = None
        self._continued_job_ids: list[str] = list(continued_job_ids or [])
        # One queue row per sink for each batch. Empty for a run without sink runs, which keeps one row.
        self._run_sinks: list[RunSink] = list(run_sinks or [])

        with _queue_db_errors():
            self._conn = _connect_with_retry(database_url)
        self._batches_sent = 0
        # The most recent staged batch, its cumulative row count and its loaded-prefix cursor, kept out
        # of the queue until the next batch arrives or the run ends, so the run's last row can carry
        # the final flag itself.
        self._held: tuple[BatchWriteResult, int, dict[str, Any] | None] | None = None

    @property
    def sync_type(self) -> SyncTypeLiteral:
        return self._sync_type

    @property
    def is_first_ever_sync(self) -> bool:
        return self._is_first_ever_sync

    @is_first_ever_sync.setter
    def is_first_ever_sync(self, value: bool) -> None:
        self._is_first_ever_sync = value

    @property
    def replace_scope(self) -> ReplaceScopeRef | None:
        """Set before the run's first batch, so every queue row of the run carries it."""
        return self._replace_scope

    @replace_scope.setter
    def replace_scope(self, value: ReplaceScopeRef | None) -> None:
        self._replace_scope = value

    @property
    def has_held_batch(self) -> bool:
        return self._held is not None

    def hold_batch(
        self,
        batch_result: BatchWriteResult,
        *,
        cumulative_row_count: int,
        loaded_prefix_cursor: dict[str, Any] | None = None,
    ) -> None:
        """Stage a batch's queue row, inserting the previously held one as a non-final row.

        The parquet file is already durable when this is called; only the queue row waits. Holding
        one row back is what lets `send_final_batch` flag the run's last data row as final instead of
        inserting a second row for it, which the loader would have to process twice.

        Superseding runs on the staging of batch 0, not on its insert, so it keeps firing at the
        same point of the run it always has.
        """
        if batch_result.batch_index == 0 and not self._is_resume:
            self._supersede_other_runs()
        previous = self._held
        self._held = (batch_result, cumulative_row_count, loaded_prefix_cursor)
        if previous is not None:
            self._insert(
                previous[0],
                is_final_batch=False,
                cumulative_row_count=previous[1],
                loaded_prefix_cursor=previous[2],
            )

    def release_held_batch(self) -> bool:
        """Insert the held batch as a non-final row now. Returns whether a row was inserted.

        For a resumable source, whose cursor commit promises that every yielded row is loadable,
        the held row has to be in the queue before that commit lands.
        """
        held = self._held
        if held is None:
            return False
        self._held = None
        self._insert(held[0], is_final_batch=False, cumulative_row_count=held[1], loaded_prefix_cursor=held[2])
        return True

    def send_final_batch(
        self,
        last_batch: BatchWriteResult,
        *,
        total_batches: int,
        total_rows: int,
        data_folder: str,
        schema_path: str | None,
    ) -> None:
        """Mark the run complete: the held last batch becomes the final row.

        When nothing is held (a resumable source released it before a cursor commit), the last
        batch is inserted a second time as a final-only marker, which the loader still accepts.
        """
        held = self._held
        self._held = None
        final_batch = last_batch if held is None else held[0]
        self._insert(
            final_batch,
            is_final_batch=True,
            total_batches=total_batches,
            total_rows=total_rows,
            data_folder=data_folder,
            schema_path=schema_path,
            cumulative_row_count=total_rows,
        )

    def send_final_batch_for_resumed_run(self, run_uuid: str) -> None:
        """Append a final-only copy of the last queued row from an earlier attempt, one per sink when the run has sinks."""
        if self._run_sinks:
            self._send_final_batch_for_resumed_run_per_sink(run_uuid)
            return
        with _queue_db_errors():
            cursor = self._conn.execute(
                f"""
        INSERT INTO {BATCH_TABLE} (
            team_id, schema_id, source_id, job_id, run_uuid,
            batch_index, s3_path, row_count, byte_size, is_final_batch,
            total_batches, total_rows, sync_type, cumulative_row_count,
            resource_name, is_resume, is_first_ever_sync, metadata, destination_ids, created_at
        )
        SELECT
            team_id, schema_id, source_id, job_id, run_uuid,
            batch_index, s3_path, row_count, byte_size, TRUE,
            batch_index + 1, cumulative_row_count, sync_type, cumulative_row_count,
            resource_name, is_resume, is_first_ever_sync, metadata, destination_ids, now()
        FROM {BATCH_TABLE}
        WHERE job_id = %(job_id)s AND run_uuid = %(run_uuid)s
        ORDER BY batch_index DESC, created_at DESC
        LIMIT 1
                """,
                {"job_id": self._job_id, "run_uuid": run_uuid},
            )
        if cursor.rowcount != 1:
            raise RuntimeError(f"Could not finalize resumed queue run {run_uuid}")
        self._batches_sent += 1
        self._logger.info("resumed_run_final_batch_inserted", run_uuid=run_uuid)

    def _send_final_batch_for_resumed_run_per_sink(self, run_uuid: str) -> None:
        """Copy the last queued row of each sink as its final row.

        The earlier attempt may have queued rows with no sink id, from a worker that predates sinks.
        Those count as one more group, and their copy completes every sink of the job.
        """
        columns = ", ".join(_INSERT_COLUMNS)
        with _queue_db_errors():
            cursor = self._conn.execute(
                f"""
        INSERT INTO {BATCH_TABLE} ({columns}, created_at)
        SELECT
            team_id, schema_id, source_id, job_id, run_uuid,
            batch_index, s3_path, row_count, byte_size, TRUE,
            batch_index + 1, cumulative_row_count, sync_type, cumulative_row_count,
            resource_name, is_resume, is_first_ever_sync, metadata, destination_ids, now()
        FROM (
            SELECT DISTINCT ON (metadata->>'sink_id') *
            FROM {BATCH_TABLE}
            WHERE job_id = %(job_id)s AND run_uuid = %(run_uuid)s
            ORDER BY metadata->>'sink_id', batch_index DESC, created_at DESC
        ) last_rows
                """,
                {"job_id": self._job_id, "run_uuid": run_uuid},
            )
        if cursor.rowcount < 1:
            raise RuntimeError(f"Could not finalize resumed queue run {run_uuid}")
        self._batches_sent += 1
        self._logger.info("resumed_run_final_batch_inserted", run_uuid=run_uuid, rows=cursor.rowcount)

    def send_batch_notification(
        self,
        batch_result: BatchWriteResult,
        is_final_batch: bool = False,
        total_batches: Optional[int] = None,
        total_rows: Optional[int] = None,
        data_folder: Optional[str] = None,
        schema_path: Optional[str] = None,
        cumulative_row_count: int = 0,
    ) -> None:
        """Insert a batch row into the Postgres queue immediately."""
        if batch_result.batch_index == 0 and not self._is_resume:
            self._supersede_other_runs()
        self._insert(
            batch_result,
            is_final_batch=is_final_batch,
            total_batches=total_batches,
            total_rows=total_rows,
            data_folder=data_folder,
            schema_path=schema_path,
            cumulative_row_count=cumulative_row_count,
        )

    def _supersede_other_runs(self) -> None:
        # One-shot, at the start of a fresh (non-resume) run: stalled sibling runs of
        # this job go terminal so their batches can't double-load. Runs the loader is
        # still draining are spared (see supersede_other_runs); a spared run that
        # stalls later is recovered by the reconcile sweep's stranded-run pass.
        #
        # A full_refresh is the exception: this run's batch 0 overwrites the table, so
        # an older attempt's loaded rows are gone either way and sparing it only leaves
        # its batches clogging the serial per-(team, schema) gate.
        #
        # An append is the same: the loader removes an older attempt's rows when this
        # run's batch 0 arrives (see `load/append_rollback.py`).
        #
        # A run with a replace scope is the same: its batch 0 deletes the rows of every
        # file it reads again, which covers every file an older attempt of the run read.
        with _queue_db_errors():
            superseded = BatchQueue.supersede_other_runs(
                self._conn,
                job_id=self._job_id,
                current_run_uuid=self._run_uuid,
                spare_runs_with_progress=(
                    self._sync_type != "full_refresh"
                    and not (self._sync_type == "append" and settings.DATA_WAREHOUSE_APPEND_ROLLBACK_ENABLED)
                    and self._replace_scope is None
                ),
            )
        if superseded > 0:
            self._logger.info("superseded_old_run_batches", count=superseded)

    def _insert(
        self,
        batch_result: BatchWriteResult,
        *,
        is_final_batch: bool,
        total_batches: Optional[int] = None,
        total_rows: Optional[int] = None,
        data_folder: Optional[str] = None,
        schema_path: Optional[str] = None,
        cumulative_row_count: int = 0,
        loaded_prefix_cursor: dict[str, Any] | None = None,
    ) -> None:
        metadata: dict[str, Any] = {}
        if data_folder is not None:
            metadata["data_folder"] = data_folder
        if schema_path is not None:
            metadata["schema_path"] = schema_path
        if self._primary_keys is not None:
            metadata["primary_keys"] = self._primary_keys
        if self._partition_count is not None:
            metadata["partition_count"] = self._partition_count
        if self._partition_size is not None:
            metadata["partition_size"] = self._partition_size
        if self._partition_keys is not None:
            metadata["partition_keys"] = self._partition_keys
        if self._partition_format is not None:
            metadata["partition_format"] = self._partition_format
        if self._partition_mode is not None:
            metadata["partition_mode"] = self._partition_mode
        if self._cdc_write_mode is not None:
            metadata["cdc_write_mode"] = self._cdc_write_mode
        if self._cdc_table_mode is not None:
            metadata["cdc_table_mode"] = self._cdc_table_mode
        # Producer runs inside a Temporal activity; pass ids through so the consumer
        # can bind log context without re-querying ExternalDataJob.
        if self._workflow_id is not None:
            metadata["workflow_id"] = self._workflow_id
        if self._workflow_run_id is not None:
            metadata["workflow_run_id"] = self._workflow_run_id
        metadata["timestamp_ns"] = batch_result.timestamp_ns
        if batch_result.arrow_bytes is not None:
            metadata["arrow_bytes"] = batch_result.arrow_bytes
        if self._external_destination_ids is not None:
            metadata["external_destination_ids"] = self._external_destination_ids
        if loaded_prefix_cursor is not None:
            metadata[LOADED_PREFIX_CURSOR_KEY] = loaded_prefix_cursor
        if self._replace_scope is not None:
            metadata["replace_scope"] = self._replace_scope.to_dict()
        if self._continued_job_ids:
            metadata["continued_job_ids"] = self._continued_job_ids

        params: dict[str, Any] = {
            "team_id": self._team_id,
            "schema_id": self._schema_id,
            "source_id": self._source_id,
            "job_id": self._job_id,
            "run_uuid": self._run_uuid,
            "batch_index": batch_result.batch_index,
            "s3_path": batch_result.s3_path,
            "row_count": batch_result.row_count,
            "byte_size": batch_result.byte_size,
            "is_final_batch": is_final_batch,
            "total_batches": total_batches,
            "total_rows": total_rows,
            "sync_type": self._sync_type,
            "cumulative_row_count": cumulative_row_count,
            "resource_name": self._resource_name,
            "is_resume": self._is_resume,
            "is_first_ever_sync": self._is_first_ever_sync,
            "metadata": json.dumps(metadata),
            "destination_ids": json.dumps(self._destination_ids),
        }
        if self._run_sinks:
            self._insert_for_each_sink(params, metadata)
        else:
            self._insert_one(params)

        self._batches_sent += 1
        if is_final_batch:
            self._logger.info(
                "batch_inserted_to_postgres_queue",
                batch_index=batch_result.batch_index,
                is_final_batch=True,
                total_batches=total_batches,
                total_rows=total_rows,
            )
        else:
            self._logger.debug(
                "batch_inserted_to_postgres_queue",
                batch_index=batch_result.batch_index,
                is_final_batch=False,
            )

    def _insert_one(self, params: dict[str, Any]) -> None:
        with _queue_db_errors():
            self._conn.execute(
                f"""
        INSERT INTO {BATCH_TABLE} (
            team_id, schema_id, source_id, job_id, run_uuid,
            batch_index, s3_path, row_count, byte_size, is_final_batch,
            total_batches, total_rows, sync_type, cumulative_row_count,
            resource_name, is_resume, is_first_ever_sync, metadata, destination_ids, created_at
        ) VALUES (
            %(team_id)s, %(schema_id)s, %(source_id)s, %(job_id)s, %(run_uuid)s,
            %(batch_index)s, %(s3_path)s, %(row_count)s, %(byte_size)s, %(is_final_batch)s,
            %(total_batches)s, %(total_rows)s, %(sync_type)s, %(cumulative_row_count)s,
            %(resource_name)s, %(is_resume)s, %(is_first_ever_sync)s, %(metadata)s, %(destination_ids)s, now()
        )
                """,
                params,
            )

    def _insert_for_each_sink(self, params: dict[str, Any], metadata: dict[str, Any]) -> None:
        """Queue the batch once per sink, in one statement, so no sink can miss a batch another one got.

        The warehouse sink's row names no destination, which the loader reads as the warehouse write.
        An external sink's row names only its own destination, which the loader reads as a delivery.
        """
        rows: list[dict[str, Any]] = []
        for sink in self._run_sinks:
            destination_ids = [sink.external_destination_id] if sink.external_destination_id else []
            rows.append(
                {
                    **params,
                    "metadata": json.dumps(
                        {**metadata, "external_destination_ids": destination_ids, "sink_id": sink.sink_id}
                    ),
                    "destination_ids": json.dumps(destination_ids),
                }
            )
        row_placeholder = "(" + ", ".join(["%s"] * len(_INSERT_COLUMNS)) + ", now())"
        with _queue_db_errors():
            self._conn.execute(
                f"INSERT INTO {BATCH_TABLE} ({', '.join(_INSERT_COLUMNS)}, created_at) "
                f"VALUES {', '.join([row_placeholder] * len(rows))}",
                [row[column] for row in rows for column in _INSERT_COLUMNS],
            )

    def flush(self, timeout: Optional[float] = None) -> int:
        """No-op — inserts are durable on commit. Returns count of batches sent since last flush."""
        count = self._batches_sent
        self._batches_sent = 0
        return count

    def close(self) -> None:
        """Close the Postgres connection."""
        if not self._conn.closed:
            self._conn.close()
