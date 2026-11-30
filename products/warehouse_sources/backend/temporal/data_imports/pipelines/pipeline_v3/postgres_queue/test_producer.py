import json
import dataclasses
from typing import Any

import pytest
from unittest.mock import MagicMock, PropertyMock, patch

import psycopg

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.sink_runs import RunSink
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ReplaceScopeRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer import (
    PostgresProducer,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import BatchWriteResult
from products.warehouse_sources.backend.temporal.data_imports.util import PostHogInternalDatabaseError
from products.warehouse_sources_queue.backend.core.jobs_db import BATCH_TABLE
from products.warehouse_sources_queue.backend.testing import (
    ensure_queue_tables,
    get_test_database_url,
    truncate_queue_tables,
)


def _default_kwargs(**kwargs: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "database_url": "postgres://unused:unused@localhost/unused",
        "team_id": 1,
        "job_id": "job-1",
        "schema_id": "schema-1",
        "source_id": "source-1",
        "resource_name": "test_resource",
        "sync_type": "full_refresh",
        "run_uuid": "run-1",
        "logger": MagicMock(),
    }
    defaults.update(kwargs)
    return defaults


def _make_producer(**kwargs: Any) -> PostgresProducer:
    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.psycopg"
    ) as mock_psycopg:
        mock_conn = MagicMock()
        mock_psycopg.Connection.connect.return_value = mock_conn
        producer = PostgresProducer(**_default_kwargs(**kwargs))
    return producer


def _make_batch_result(batch_index: int = 0) -> BatchWriteResult:
    return BatchWriteResult(
        batch_index=batch_index,
        s3_path="s3://bucket/path",
        row_count=100,
        byte_size=1024,
        timestamp_ns=123456789,
    )


def _mock_conn(producer: PostgresProducer) -> Any:
    return producer._conn


class TestPostgresProducerConnectRetry:
    _CONNECT_TARGET = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.psycopg.Connection.connect"
    _SLEEP_TARGET = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.time.sleep"

    def test_recovers_from_transient_connection_drop(self) -> None:
        mock_conn = MagicMock()
        with (
            patch(
                self._CONNECT_TARGET,
                side_effect=[psycopg.OperationalError("server closed the connection unexpectedly"), mock_conn],
            ),
            patch(self._SLEEP_TARGET) as mock_sleep,
        ):
            producer = PostgresProducer(**_default_kwargs())

        assert producer._conn is mock_conn
        mock_sleep.assert_called_once()

    def test_raises_once_retries_are_exhausted(self) -> None:
        with (
            patch(
                self._CONNECT_TARGET,
                side_effect=psycopg.OperationalError("server closed the connection unexpectedly"),
            ) as mock_connect,
            patch(self._SLEEP_TARGET),
        ):
            with pytest.raises(PostHogInternalDatabaseError):
                PostgresProducer(**_default_kwargs())

        assert mock_connect.call_count == 3

    def test_disables_prepared_statements(self) -> None:
        # The queue DB sits behind a transaction pooler: psycopg's default prepare_threshold
        # server-prepares a statement after 5 identical executions, and a later Bind can land on
        # a backend that never saw the Parse ("unable to bind ... cannot get parse message").
        mock_conn = MagicMock()
        with patch(self._CONNECT_TARGET, return_value=mock_conn):
            producer = PostgresProducer(**_default_kwargs())

        assert producer._conn.prepare_threshold is None


class TestPostgresProducerSendBatch:
    def test_inserts_row_on_send(self) -> None:
        producer = _make_producer()
        batch_result = _make_batch_result(batch_index=1)

        producer.send_batch_notification(batch_result)

        mock = _mock_conn(producer)
        mock.execute.assert_called_once()
        sql = mock.execute.call_args[0][0]
        params = mock.execute.call_args[0][1]
        assert "INSERT INTO" in sql
        assert params["team_id"] == 1
        assert params["s3_path"] == "s3://bucket/path"
        assert params["row_count"] == 100
        assert params["batch_index"] == 1

    def test_metadata_includes_optional_fields(self) -> None:
        producer = _make_producer(
            primary_keys=["id"],
            partition_count=4,
            cdc_write_mode="upsert",
            cdc_table_mode="merge",
        )
        producer.replace_scope = ReplaceScopeRef(column="_file_name", manifest_path="s3://bucket/manifest.parquet")
        batch_result = dataclasses.replace(_make_batch_result(batch_index=1), arrow_bytes=4096)

        producer.send_batch_notification(batch_result)

        mock = _mock_conn(producer)
        params = mock.execute.call_args[0][1]
        metadata = json.loads(params["metadata"])
        assert metadata["arrow_bytes"] == 4096
        assert metadata["primary_keys"] == ["id"]
        assert metadata["partition_count"] == 4
        assert metadata["cdc_write_mode"] == "upsert"
        assert metadata["cdc_table_mode"] == "merge"
        assert metadata["replace_scope"] == {"column": "_file_name", "manifest_path": "s3://bucket/manifest.parquet"}
        assert metadata["timestamp_ns"] == 123456789


class TestPostgresProducerFlush:
    def test_returns_count_and_resets(self) -> None:
        producer = _make_producer()
        producer.send_batch_notification(_make_batch_result(batch_index=1))
        producer.send_batch_notification(_make_batch_result(batch_index=2))
        producer.send_batch_notification(_make_batch_result(batch_index=3))

        count = producer.flush()

        assert count == 3

        count = producer.flush()
        assert count == 0

    def test_flush_with_no_batches(self) -> None:
        producer = _make_producer()

        assert producer.flush() == 0


class TestPostgresProducerClose:
    def test_closes_connection(self) -> None:
        producer = _make_producer()
        mock = _mock_conn(producer)
        type(mock).closed = PropertyMock(return_value=False)

        producer.close()

        mock.close.assert_called_once()

    def test_close_idempotent(self) -> None:
        producer = _make_producer()
        mock = _mock_conn(producer)
        type(mock).closed = PropertyMock(return_value=True)

        producer.close()

        mock.close.assert_not_called()


class TestPostgresProducerSupersede:
    def test_supersedes_old_runs_on_batch_zero(self) -> None:
        producer = _make_producer(is_resume=False)
        batch_result = _make_batch_result(batch_index=0)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
            return_value=2,
        ) as mock_supersede:
            producer.send_batch_notification(batch_result)

        mock_supersede.assert_called_once_with(
            producer._conn,
            job_id="job-1",
            current_run_uuid="run-1",
            spare_runs_with_progress=False,
        )

    @pytest.mark.parametrize(
        "sync_type,replaces_rows,spare",
        [
            ("full_refresh", False, False),
            ("incremental", False, True),
            ("incremental", True, False),
            ("append", False, False),
            ("cdc", False, True),
        ],
    )
    def test_only_full_refresh_append_and_replace_scope_supersede_a_run_that_is_still_loading(
        self, settings: Any, sync_type: str, replaces_rows: bool, spare: bool
    ) -> None:
        """A fresh full_refresh overwrites the table on batch 0, and the loader removes an older
        append attempt's rows on batch 0, and a run with a replace scope deletes on batch 0 the rows of
        every file an older attempt read, so the loaded rows of an older attempt are discarded
        either way and its queued batches are dead weight on the serial per-schema gate. The other
        sync types keep the sparing rule, because partially merged work survives."""
        settings.DATA_WAREHOUSE_APPEND_ROLLBACK_ENABLED = True
        producer = _make_producer(is_resume=False, sync_type=sync_type)
        if replaces_rows:
            producer.replace_scope = ReplaceScopeRef(column="_file_name", manifest_path="s3://bucket/manifest.parquet")
        batch_result = _make_batch_result(batch_index=0)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
            return_value=0,
        ) as mock_supersede:
            producer.send_batch_notification(batch_result)

        assert mock_supersede.call_args.kwargs["spare_runs_with_progress"] is spare

    def test_append_spares_a_loading_run_when_rollback_is_disabled(self, settings: Any) -> None:
        settings.DATA_WAREHOUSE_APPEND_ROLLBACK_ENABLED = False
        producer = _make_producer(is_resume=False, sync_type="append")

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
            return_value=0,
        ) as mock_supersede:
            producer.send_batch_notification(_make_batch_result(batch_index=0))

        assert mock_supersede.call_args.kwargs["spare_runs_with_progress"] is True

    def test_does_not_supersede_on_non_zero_batch(self) -> None:
        producer = _make_producer(is_resume=False)
        batch_result = _make_batch_result(batch_index=1)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
        ) as mock_supersede:
            producer.send_batch_notification(batch_result)

        mock_supersede.assert_not_called()

    def test_does_not_supersede_on_resume(self) -> None:
        producer = _make_producer(is_resume=True)
        batch_result = _make_batch_result(batch_index=0)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
        ) as mock_supersede:
            producer.send_batch_notification(batch_result)

        mock_supersede.assert_not_called()

    @pytest.mark.parametrize(
        "queue_error,expected_type",
        [
            (
                psycopg.errors.ProtocolViolation(
                    "server login has been failing, cached error: connect failed (server_login_retry)"
                ),
                PostHogInternalDatabaseError,
            ),
            (psycopg.errors.UndefinedTable("relation does not exist"), psycopg.errors.UndefinedTable),
        ],
    )
    def test_transient_queue_db_errors_are_raised_as_internal_database_errors(
        self, queue_error: psycopg.Error, expected_type: type[Exception]
    ) -> None:
        producer = _make_producer(is_resume=False)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
            side_effect=queue_error,
        ):
            with pytest.raises(expected_type) as exc_info:
                producer.send_batch_notification(_make_batch_result(batch_index=0))

        assert type(exc_info.value) is expected_type


class TestPostgresProducerProperties:
    def test_sync_type_property(self) -> None:
        producer = _make_producer(sync_type="incremental")

        assert producer.sync_type == "incremental"

    def test_is_first_ever_sync_property(self) -> None:
        producer = _make_producer(is_first_ever_sync=True)

        assert producer.is_first_ever_sync is True

        producer.is_first_ever_sync = False
        assert producer.is_first_ever_sync is False


def _inserted_rows(producer: PostgresProducer) -> list[tuple[int, bool]]:
    return [
        (call.args[1]["batch_index"], call.args[1]["is_final_batch"])
        for call in _mock_conn(producer).execute.call_args_list
        if "INSERT INTO" in call.args[0]
    ]


class TestPostgresProducerHeldBatch:
    # A run whose last data row is not its own final marker makes the loader read that parquet
    # file twice: once to write it, once to finish the run.

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
        return_value=0,
    )
    def test_the_last_data_row_carries_the_final_flag(self, _supersede: MagicMock) -> None:
        producer = _make_producer()
        batches = [_make_batch_result(batch_index=i) for i in range(3)]

        for index, batch in enumerate(batches):
            producer.hold_batch(batch, cumulative_row_count=100 * (index + 1))
            assert _inserted_rows(producer) == [(i, False) for i in range(index)]
        producer.send_final_batch(batches[-1], total_batches=3, total_rows=300, data_folder="s3://d", schema_path=None)

        assert _inserted_rows(producer) == [(0, False), (1, False), (2, True)]
        final_params = _mock_conn(producer).execute.call_args_list[-1].args[1]
        assert (final_params["total_batches"], final_params["total_rows"], final_params["cumulative_row_count"]) == (
            3,
            300,
            300,
        )

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
        return_value=0,
    )
    def test_a_single_batch_run_inserts_exactly_one_row(self, _supersede: MagicMock) -> None:
        producer = _make_producer()
        batch = _make_batch_result(batch_index=0)

        producer.hold_batch(batch, cumulative_row_count=100)
        producer.send_final_batch(batch, total_batches=1, total_rows=100, data_folder="s3://d", schema_path="s3://s")

        assert _inserted_rows(producer) == [(0, True)]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
        return_value=0,
    )
    def test_a_released_row_leaves_the_final_marker_as_a_second_row(self, _supersede: MagicMock) -> None:
        # A resumable source releases the held row before it commits a cursor. The run still needs a
        # final marker, and the loader still accepts the last batch repeated with the flag set.
        producer = _make_producer()
        batch = _make_batch_result(batch_index=0)

        producer.hold_batch(batch, cumulative_row_count=100)
        assert producer.release_held_batch() is True
        assert producer.release_held_batch() is False
        producer.send_final_batch(batch, total_batches=1, total_rows=100, data_folder="s3://d", schema_path=None)

        assert _inserted_rows(producer) == [(0, False), (0, True)]

    def test_a_zero_batch_continuation_finalizes_the_previous_queue_run(self) -> None:
        producer = _make_producer()
        _mock_conn(producer).execute.return_value.rowcount = 1

        producer.send_final_batch_for_resumed_run("workflow-run-a1")

        query, params = _mock_conn(producer).execute.call_args.args
        assert "batch_index + 1, cumulative_row_count" in query
        assert params == {"job_id": "job-1", "run_uuid": "workflow-run-a1"}

    def test_a_zero_batch_continuation_fails_if_the_previous_queue_run_is_missing(self) -> None:
        producer = _make_producer()
        _mock_conn(producer).execute.return_value.rowcount = 0

        with pytest.raises(RuntimeError, match="Could not finalize resumed queue run"):
            producer.send_final_batch_for_resumed_run("workflow-run-a1")

    def test_superseding_fires_when_batch_zero_is_staged_not_when_it_is_inserted(self) -> None:
        # Holding the row back must not delay retiring the previous attempt's stalled batches, or
        # they stay claimable for one extra batch of extraction time.
        producer = _make_producer(is_resume=False)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer.BatchQueue.supersede_other_runs",
            return_value=0,
        ) as mock_supersede:
            producer.hold_batch(_make_batch_result(batch_index=0), cumulative_row_count=100)

        mock_supersede.assert_called_once_with(
            producer._conn, job_id="job-1", current_run_uuid="run-1", spare_runs_with_progress=False
        )
        assert _inserted_rows(producer) == []


_WAREHOUSE_SINK = RunSink(sink_id="sink-warehouse", external_destination_id=None)
_POSTGRES_SINK = RunSink(sink_id="sink-postgres", external_destination_id="dest-postgres")


@pytest.fixture
def queue_db_url(transactional_db: None) -> str:
    url = get_test_database_url()
    with psycopg.Connection.connect(url, autocommit=True) as conn:
        ensure_queue_tables(conn)
        truncate_queue_tables(conn)
    return url


@frozen
class _QueuedRow:
    batch_index: int
    is_final: bool
    sink_id: str | None
    destination_ids: list[str]
    external_destination_ids: list[str] | None


def _queued_rows(url: str) -> list[_QueuedRow]:
    with psycopg.Connection.connect(url, autocommit=True) as conn:
        rows = conn.execute(
            f"SELECT batch_index, is_final_batch, metadata, destination_ids FROM {BATCH_TABLE} "
            "ORDER BY batch_index, metadata->>'sink_id', created_at"
        ).fetchall()
    return [
        _QueuedRow(
            batch_index=batch_index,
            is_final=is_final,
            sink_id=_json(metadata).get("sink_id"),
            destination_ids=_json(destination_ids),
            external_destination_ids=_json(metadata).get("external_destination_ids"),
        )
        for batch_index, is_final, metadata, destination_ids in rows
    ]


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _real_producer(url: str, **kwargs: Any) -> PostgresProducer:
    return PostgresProducer(
        **_default_kwargs(
            database_url=url,
            destination_ids=["dest-warehouse", "dest-postgres"],
            external_destination_ids=["dest-postgres"],
            **kwargs,
        )
    )


def _finish(producer: PostgresProducer, last_batch: BatchWriteResult) -> None:
    producer.send_final_batch(last_batch, total_batches=2, total_rows=200, data_folder="folder", schema_path=None)


class TestPostgresProducerRunSinks:
    def test_each_sink_gets_its_own_row_of_every_batch(self, queue_db_url: str) -> None:
        producer = _real_producer(queue_db_url, run_sinks=[_WAREHOUSE_SINK, _POSTGRES_SINK])

        producer.hold_batch(_make_batch_result(0), cumulative_row_count=100)
        producer.hold_batch(_make_batch_result(1), cumulative_row_count=200)
        _finish(producer, _make_batch_result(1))
        producer.close()

        assert [
            (row.batch_index, row.is_final, row.sink_id, row.destination_ids, row.external_destination_ids)
            for row in _queued_rows(queue_db_url)
        ] == [
            (0, False, "sink-postgres", ["dest-postgres"], ["dest-postgres"]),
            (0, False, "sink-warehouse", [], []),
            (1, True, "sink-postgres", ["dest-postgres"], ["dest-postgres"]),
            (1, True, "sink-warehouse", [], []),
        ]

    def test_a_released_batch_leaves_a_final_marker_per_sink(self, queue_db_url: str) -> None:
        producer = _real_producer(queue_db_url, run_sinks=[_WAREHOUSE_SINK, _POSTGRES_SINK])

        producer.hold_batch(_make_batch_result(0), cumulative_row_count=100)
        producer.release_held_batch()
        _finish(producer, _make_batch_result(0))
        producer.close()

        assert [(row.batch_index, row.is_final, row.sink_id) for row in _queued_rows(queue_db_url)] == [
            (0, False, "sink-postgres"),
            (0, True, "sink-postgres"),
            (0, False, "sink-warehouse"),
            (0, True, "sink-warehouse"),
        ]

    def test_without_sinks_a_batch_keeps_one_row_for_every_destination(self, queue_db_url: str) -> None:
        producer = _real_producer(queue_db_url)

        producer.hold_batch(_make_batch_result(0), cumulative_row_count=100)
        _finish(producer, _make_batch_result(0))
        producer.close()

        assert [
            (row.batch_index, row.is_final, row.sink_id, row.destination_ids, row.external_destination_ids)
            for row in _queued_rows(queue_db_url)
        ] == [(0, True, None, ["dest-warehouse", "dest-postgres"], ["dest-postgres"])]

    @pytest.mark.parametrize(
        ("earlier_sinks", "expected_finals"),
        [
            pytest.param([_WAREHOUSE_SINK, _POSTGRES_SINK], ["sink-postgres", "sink-warehouse"], id="sink_rows"),
            # A worker that predates sinks queued the earlier attempt. Its copy completes every sink.
            pytest.param([], [None], id="rows_without_sinks"),
        ],
    )
    def test_a_resumed_run_with_no_new_rows_finishes_every_sink(
        self, queue_db_url: str, earlier_sinks: list[RunSink], expected_finals: list[str | None]
    ) -> None:
        earlier = _real_producer(queue_db_url, run_sinks=earlier_sinks)
        earlier.hold_batch(_make_batch_result(0), cumulative_row_count=100)
        earlier.hold_batch(_make_batch_result(1), cumulative_row_count=200)
        earlier.release_held_batch()
        earlier.close()

        resumed = _real_producer(queue_db_url, run_sinks=[_WAREHOUSE_SINK, _POSTGRES_SINK], is_resume=True)
        resumed.send_final_batch_for_resumed_run("run-1")
        resumed.close()

        finals = [(row.batch_index, row.sink_id) for row in _queued_rows(queue_db_url) if row.is_final]
        assert finals == [(1, sink) for sink in expected_finals]
