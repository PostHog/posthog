import typing
import datetime as dt
from typing import Any

import pytest
import unittest.mock

import pyarrow as pa
import deltalake
import structlog
from structlog.testing import capture_logs

from posthog.hogql.query import execute_hogql_query

from posthog.sync import database_sync_to_async

from products.data_modeling.backend.facade.contracts import SnapshotDisabledError, SnapshotRunConflictError
from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery
from products.data_modeling.backend.logic.snapshot import (
    SNAPSHOT_LOCK_TTL,
    begin_snapshot_run,
    finish_snapshot_run,
    reset_history_state,
)
from products.data_modeling.backend.temporal.activities.incremental_write import DuplicateUniqueKeyError
from products.data_modeling.backend.temporal.activities.materialize_view import (
    MaterializeViewInputs,
    get_aws_storage_options,
    materialize_view_activity,
)
from products.data_modeling.backend.temporal.activities.prepare_queryable_table import (
    PrepareQueryableTableInputs,
    prepare_queryable_table_activity,
)
from products.data_modeling.backend.temporal.activities.snapshot_write import (
    VALID_FROM,
    VALID_TO,
    SnapshotContractError,
    SnapshotEmptyResultError,
    SnapshotHistoryUnreadableError,
)
from products.data_modeling.backend.temporal.tests.test_materialize_view_incremental import (
    _fails_when_window_holds,
    _rows,
    _run,
    _run_windowed,
    _settings,
    _WindowedSource,
)
from products.data_modeling.backend.temporal.workflows.materialize_view import (
    MATERIALIZE_VIEW_RETRY_POLICY,
    MATERIALIZE_VIEW_TIMEOUT,
)
from products.warehouse_sources.backend.facade.models import DataWarehouseTable

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db]

MATERIALIZE_VIEW = "products.data_modeling.backend.temporal.activities.materialize_view"
PLAN_FIELDS: list[pa.Field] = [pa.field("id", pa.int64()), pa.field("plan", pa.string())]
SNAPSHOT = {"strategy": "check", "unique_key": ["id"]}
TYPES = [("id", "Int64"), ("plan", "String")]


def _batch(rows: list[tuple[int | None, str]]) -> pa.RecordBatch:
    return pa.RecordBatch.from_pylist(
        [{"id": id, "plan": plan} for id, plan in rows],
        schema=pa.schema(PLAN_FIELDS),
    )


def _enabled(enabled: bool = True):
    return unittest.mock.patch(f"{MATERIALIZE_VIEW}.snapshot_materialization_enabled", return_value=enabled)


async def _configure(asaved_query, state: dict | None = None) -> None:
    asaved_query.snapshot_config = SNAPSHOT
    asaved_query.snapshot_state = state
    await database_sync_to_async(asaved_query.save)(update_fields=["snapshot_config", "snapshot_state"])


async def _new_job(ateam, asaved_query) -> DataModelingJob:
    return await database_sync_to_async(DataModelingJob.objects.create)(
        team=ateam, saved_query=asaved_query, status=DataModelingJob.Status.RUNNING, workflow_id="test-workflow"
    )


async def _snapshot_run(activity_environment, ateam, anode, job, adag, rows):
    return await _run(activity_environment, ateam, anode, job, adag, _batch(rows), column_types=TYPES)


def _versions(history_table_uri: str) -> list[tuple[int, str, bool]]:
    table = deltalake.DeltaTable(history_table_uri, storage_options=get_aws_storage_options()).to_pyarrow_table()
    rows = table.sort_by([("id", "ascending"), (VALID_FROM, "ascending")]).to_pylist()
    return [(row["id"], row["plan"], row[VALID_TO] is None) for row in rows]


@pytest.mark.usefixtures("minio_client")
class TestSnapshotMaterialization:
    async def test_runs_keep_the_current_table_and_record_every_version(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        second_job = await _new_job(ateam, asaved_query)

        with _settings(bucket_name), _enabled(), capture_logs() as logs:
            with unittest.mock.patch(f"{MATERIALIZE_VIEW}.LOGGER", structlog.get_logger(MATERIALIZE_VIEW)):
                await _snapshot_run(activity_environment, ateam, anode, ajob, adag, [(1, "free"), (2, "free")])
                result = await _snapshot_run(
                    activity_environment, ateam, anode, second_job, adag, [(1, "paid"), (3, "free")]
                )

        current = deltalake.DeltaTable(result.table_uri, storage_options=get_aws_storage_options()).to_pyarrow_table()
        assert sorted(current.to_pylist(), key=lambda row: row["id"]) == [
            {"id": 1, "plan": "paid"},
            {"id": 3, "plan": "free"},
        ]
        await database_sync_to_async(asaved_query.refresh_from_db)()
        state = asaved_query.snapshot_state
        assert (state["run_sequence"], state.get("lock_job_id")) == (2, None)
        assert _versions(state["history_table_uri"]) == [
            (1, "free", False),
            (1, "paid", True),
            (2, "free", False),
            (3, "free", True),
        ]
        await database_sync_to_async(second_job.refresh_from_db)()
        assert (second_job.run_mode, second_job.full_refresh_reason) == (DataModelingJob.RunMode.SNAPSHOT, None)
        messages = [entry["event"] for entry in logs]
        assert "Snapshot run 2: 1 added, 1 changed, 1 removed, 0 unchanged, in 1 key bucket(s)" in messages

    @pytest.mark.parametrize(
        "rows,error",
        [
            pytest.param([(1, "free"), (1, "paid")], DuplicateUniqueKeyError, id="duplicate_key"),
            pytest.param([(None, "free")], SnapshotContractError, id="null_key"),
            pytest.param([], SnapshotEmptyResultError, id="empty_result"),
        ],
    )
    async def test_a_result_without_a_history_fails_before_the_history_changes(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag, rows, error
    ):
        await _configure(asaved_query)
        second_job = await _new_job(ateam, asaved_query)

        with _settings(bucket_name), _enabled():
            await _snapshot_run(activity_environment, ateam, anode, ajob, adag, [(1, "free")])
            await database_sync_to_async(asaved_query.refresh_from_db)()
            history_table_uri = asaved_query.snapshot_state["history_table_uri"]
            with pytest.raises(error):
                await _snapshot_run(activity_environment, ateam, anode, second_job, adag, rows)

        assert _versions(history_table_uri) == [(1, "free", True)]

    async def test_a_recorded_history_that_cannot_be_read_is_never_started_over(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        missing = f"s3://{bucket_name}/gone/history"
        await _configure(asaved_query, {"run_sequence": 1, "run_job_id": "earlier", "history_table_uri": missing})

        with _settings(bucket_name), _enabled():
            with pytest.raises(SnapshotHistoryUnreadableError):
                await _snapshot_run(activity_environment, ateam, anode, ajob, adag, [(1, "free")])

        assert not deltalake.DeltaTable.is_deltatable(missing, storage_options=get_aws_storage_options())

    async def test_a_run_fails_while_another_run_holds_the_model(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        await database_sync_to_async(begin_snapshot_run)(asaved_query.id, "another-job")

        with _settings(bucket_name), _enabled(), pytest.raises(SnapshotRunConflictError):
            await _snapshot_run(activity_environment, ateam, anode, ajob, adag, [(1, "free")])

    async def test_a_run_that_loses_its_lock_while_reading_stops_before_the_history(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        second_job = await _new_job(ateam, asaved_query)
        read_on: list[bool] = []

        def stolen_after_first_batch(*args, **kwargs):
            async def generator():
                yield _batch([(1, "paid")]), TYPES
                await database_sync_to_async(DataWarehouseSavedQuery.objects.filter(pk=asaved_query.pk).update)(
                    snapshot_state={**asaved_query.snapshot_state, "lock_job_id": "another-job"}
                )
                yield _batch([(2, "paid")]), TYPES
                read_on.append(True)

            return generator()

        with _settings(bucket_name), _enabled():
            await _snapshot_run(activity_environment, ateam, anode, ajob, adag, [(1, "free")])
            await database_sync_to_async(asaved_query.refresh_from_db)()
            with (
                unittest.mock.patch(f"{MATERIALIZE_VIEW}.SNAPSHOT_LOCK_RENEW_EVERY", 0),
                unittest.mock.patch(f"{MATERIALIZE_VIEW}.hogql_table", stolen_after_first_batch),
                pytest.raises(SnapshotRunConflictError),
            ):
                await activity_environment.run(
                    materialize_view_activity,
                    MaterializeViewInputs(
                        team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(second_job.id)
                    ),
                )

        assert read_on == []
        assert _versions(asaved_query.snapshot_state["history_table_uri"]) == [(1, "free", True)]

    async def test_a_run_fails_closed_when_snapshots_are_off(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)

        with _settings(bucket_name), _enabled(False), pytest.raises(SnapshotDisabledError):
            await _snapshot_run(activity_environment, ateam, anode, ajob, adag, [(1, "free")])

        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert asaved_query.snapshot_state is None


def test_the_snapshot_lock_outlasts_an_attempt_and_its_retry_wait():
    assert SNAPSHOT_LOCK_TTL > MATERIALIZE_VIEW_TIMEOUT + typing.cast(
        dt.timedelta, MATERIALIZE_VIEW_RETRY_POLICY.maximum_interval
    )


async def _publish(activity_environment, ateam, asaved_query, job, result) -> None:
    await activity_environment.run(
        prepare_queryable_table_activity,
        PrepareQueryableTableInputs(
            team_id=ateam.pk,
            job_id=str(job.id),
            saved_query_id=str(asaved_query.id),
            table_uri=result.table_uri,
            file_uris=result.file_uris,
            row_count=result.row_count,
            file_sizes=result.file_sizes,
        ),
    )


async def _query_history(ateam, asaved_query) -> list[tuple]:
    response = await database_sync_to_async(execute_hogql_query)(
        f"SELECT id, plan, _ph_is_current FROM {asaved_query.name}_history ORDER BY id, _ph_valid_from", ateam
    )
    return [tuple(row) for row in response.results]


@pytest.mark.usefixtures("minio_client")
class TestSnapshotHistoryPublishing:
    async def test_history_is_queryable_and_a_reset_points_the_name_at_the_new_history(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        jobs = [ajob, await _new_job(ateam, asaved_query), await _new_job(ateam, asaved_query)]

        with _settings(bucket_name), _enabled():
            for job, rows in zip(jobs[:2], [[(1, "free"), (2, "free")], [(1, "paid")]]):
                result = await _snapshot_run(activity_environment, ateam, anode, job, adag, rows)
                await _publish(activity_environment, ateam, asaved_query, job, result)
            assert await _query_history(ateam, asaved_query) == [(1, "free", 0), (1, "paid", 1), (2, "free", 0)]

            await database_sync_to_async(asaved_query.refresh_from_db)()
            published = await database_sync_to_async(DataWarehouseTable.objects.get)(
                team_id=ateam.pk, name=f"{asaved_query.name}_history"
            )
            asaved_query.snapshot_state = reset_history_state(asaved_query.snapshot_state)
            await database_sync_to_async(asaved_query.save)(update_fields=["snapshot_state"])

            result = await _snapshot_run(activity_environment, ateam, anode, jobs[2], adag, [(3, "free")])
            await _publish(activity_environment, ateam, asaved_query, jobs[2], result)
            assert await _query_history(ateam, asaved_query) == [(3, "free", 1)]

        republished = await database_sync_to_async(DataWarehouseTable.objects.get)(
            team_id=ateam.pk, name=f"{asaved_query.name}_history"
        )
        assert republished.id == published.id
        assert republished.url_pattern != published.url_pattern


WINDOWED_SNAPSHOT = {"strategy": "check", "unique_key": ["day"]}
WINDOWED_ROWS = [(1, 10), (20, 20), (40, 30)]


async def _configure_windowed(asaved_query) -> None:
    asaved_query.snapshot_config = WINDOWED_SNAPSHOT
    await database_sync_to_async(asaved_query.save)(update_fields=["snapshot_config"])


def _day_versions(history_table_uri: str) -> list[tuple[int, int, bool]]:
    table = deltalake.DeltaTable(history_table_uri, storage_options=get_aws_storage_options()).to_pyarrow_table()
    rows = table.sort_by([("day", "ascending"), (VALID_FROM, "ascending")]).to_pylist()
    return [(row["day"], row["c"], row[VALID_TO] is None) for row in rows]


async def _history_uri(asaved_query) -> str:
    await database_sync_to_async(asaved_query.refresh_from_db)()
    return asaved_query.snapshot_state["history_table_uri"]


async def _windowed_run(activity_environment, ateam, anode, job, adag, rows, windows, **source_kwargs):
    source = _WindowedSource(rows, windows=windows, integer_keys=True, **source_kwargs)
    return await _run_windowed(activity_environment, ateam, anode, job, adag, source, (1, 40))


async def _interrupted_run(activity_environment, ateam, anode, job, adag) -> None:
    with pytest.raises(RuntimeError, match="worker restarted"):
        await _windowed_run(
            activity_environment,
            ateam,
            anode,
            job,
            adag,
            WINDOWED_ROWS,
            [],
            fail=_fails_when_window_holds(40, RuntimeError("worker restarted")),
        )


@pytest.mark.usefixtures("minio_client")
class TestWindowedSnapshotRead:
    async def test_a_read_too_big_for_one_query_runs_in_windows_and_records_each_key_once(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure_windowed(asaved_query)
        second_job = await _new_job(ateam, asaved_query)
        first_windows: list[Any] = []
        second_windows: list[Any] = []

        with _settings(bucket_name), _enabled():
            await _windowed_run(activity_environment, ateam, anode, ajob, adag, WINDOWED_ROWS, first_windows)
            result = await _windowed_run(
                activity_environment, ateam, anode, second_job, adag, [(1, 11), (40, 30)], second_windows
            )

        assert len(first_windows) > 1 and len(second_windows) > 1
        assert _rows(result.table_uri) == [(1, 11), (40, 30)]
        assert _day_versions(await _history_uri(asaved_query)) == [
            (1, 10, False),
            (1, 11, True),
            (20, 20, False),
            (40, 30, True),
        ]

    async def test_a_run_that_loses_its_lock_between_windows_stops_before_the_history(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure_windowed(asaved_query)
        windows: list[Any] = []
        source = _WindowedSource(WINDOWED_ROWS, windows=windows, integer_keys=True)

        def stolen_after_first_window(*args, **kwargs):
            reads = source(*args, **kwargs)
            if len(windows) < 2:
                return reads

            async def generator():
                await database_sync_to_async(DataWarehouseSavedQuery.objects.filter(pk=asaved_query.pk).update)(
                    snapshot_state={"lock_job_id": "another-job", "lock_taken_at": dt.datetime.now(dt.UTC).isoformat()}
                )
                async for item in reads:
                    yield item

            return generator()

        stolen_after_first_window.has_rows = source.has_rows  # type: ignore[attr-defined]
        stolen_after_first_window.sample_key = source.sample_key  # type: ignore[attr-defined]
        with (
            _settings(bucket_name),
            _enabled(),
            unittest.mock.patch(f"{MATERIALIZE_VIEW}.SNAPSHOT_LOCK_RENEW_EVERY", 0),
            pytest.raises(SnapshotRunConflictError),
        ):
            await _run_windowed(
                activity_environment, ateam, anode, ajob, adag, typing.cast(Any, stolen_after_first_window), (1, 40)
            )

        assert not any(window.since <= 40 and (window.until is None or window.until > 40) for window in windows)
        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert "history_table_uri" not in asaved_query.snapshot_state

    async def test_a_retried_attempt_resumes_its_runs_read_and_records_every_key(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure_windowed(asaved_query)
        retry: list[Any] = []

        with _settings(bucket_name), _enabled():
            await _interrupted_run(activity_environment, ateam, anode, ajob, adag)
            await _windowed_run(activity_environment, ateam, anode, ajob, adag, WINDOWED_ROWS, retry)

        assert retry[0].since > 1
        assert _day_versions(await _history_uri(asaved_query)) == [(1, 10, True), (20, 20, True), (40, 30, True)]

    async def test_a_new_run_reads_from_the_start_instead_of_resuming_another_runs_read(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure_windowed(asaved_query)
        second_job = await _new_job(ateam, asaved_query)
        fresh: list[Any] = []

        with _settings(bucket_name), _enabled():
            await _interrupted_run(activity_environment, ateam, anode, ajob, adag)
            await database_sync_to_async(finish_snapshot_run)(asaved_query.id, str(ajob.id))
            await _windowed_run(activity_environment, ateam, anode, second_job, adag, WINDOWED_ROWS, fresh)

        assert fresh[0].since == 1
        assert _day_versions(await _history_uri(asaved_query)) == [(1, 10, True), (20, 20, True), (40, 30, True)]

    async def test_a_null_key_in_a_windowed_read_fails_the_contract(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure_windowed(asaved_query)

        with _settings(bucket_name), _enabled(), pytest.raises(SnapshotContractError):
            await _windowed_run(activity_environment, ateam, anode, ajob, adag, [(None, 5), *WINDOWED_ROWS], [])
