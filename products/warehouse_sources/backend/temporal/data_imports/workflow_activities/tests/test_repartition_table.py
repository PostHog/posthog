import uuid
import asyncio
import datetime as dt
import contextvars
from typing import Any

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import InterfaceError, InternalError, OperationalError

import psycopg.errors
from parameterized import parameterized
from temporalio.testing import ActivityEnvironment

from posthog.exceptions_capture import ambient_exception_properties
from posthog.temporal.common.shutdown import WorkerShuttingDownError

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    TransientObjectStoreError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition import (
    RepartitionBudgetExceededError,
    RepartitionPartitionTooLargeError,
    RepartitionSchemePersistError,
    RepartitionSliceEndedError,
    RepartitionStoppedError,
    RepartitionTooLargeForBudgetError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller import (
    MAX_REPARTITION_ATTEMPTS,
    MAX_USER_REWRITE_PARTITIONS,
    partition_measurement_holds,
    repartition_activity_has_work,
    split_budget_bytes,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.repartition_table import (
    RepartitionActivityInputs,
    _defer_to_full_refresh,
    _defer_to_reset,
    _maybe_flag_pre_extraction,
    _maybe_repartition_table,
    _rewrite_deadline,
    _rewrite_slice_seconds,
)

MODULE = "products.warehouse_sources.backend.temporal.data_imports.workflow_activities.repartition_table"
CONTROLLER_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller"

TEAM_ID = 1
SCHEMA_ID = str(uuid.uuid4())
JOB_ID = str(uuid.uuid4())
SOURCE_ID = str(uuid.uuid4())
TEMP_URI = "s3://bucket/folder/table__repartition_tmp_1a2b3c4d"
OTHER_TEMP_URI = "s3://bucket/folder/table__repartition_tmp_5e6f7a8b"
CHECKPOINT = {"temp_uri": TEMP_URI, "rows_written": 10, "held_at": "2026-01-01T00:00:00+00:00"}

PENDING_TARGET = {
    "partition_mode": "datetime",
    "partition_format": "day",
    "partition_count": None,
    "partition_size": None,
    "partition_keys": ["created_at"],
    "trigger_reason": "proactive_threshold",
    "attempts": 0,
}
ADMIN_TARGET = {**PENDING_TARGET, "trigger_reason": "admin"}


def _read_only_transaction_error() -> InternalError:
    # Mirrors how Django's DatabaseErrorWrapper re-raises a psycopg error: the driver exception
    # (carrying SQLSTATE 25006) becomes __cause__.
    error = InternalError("cannot execute UPDATE in a read-only transaction")
    error.__cause__ = psycopg.errors.ReadOnlySqlTransaction("cannot execute UPDATE in a read-only transaction")
    return error


def _panic_exception(message: str) -> BaseException:
    # Stands in for pyo3's PanicException, which only exists once a rust extension module has loaded
    # it. Matched by type name in the activity, so the name is what this has to reproduce.
    return type("PanicException", (BaseException,), {})(message)


def _schema(
    *,
    name: str,
    s3_folder_name: str | None,
    pending: dict | None = PENDING_TARGET,
    swap: dict | None = None,
    rewrite: dict | None = None,
) -> MagicMock:
    schema = MagicMock()
    schema.id = SCHEMA_ID
    schema.name = name
    schema.s3_folder_name = s3_folder_name
    schema.resolved_s3_folder_name = s3_folder_name
    schema.team_id = TEAM_ID
    schema.delta_revive_required = None
    schema.is_append = False
    schema.max_partition_bytes = None
    schema.sync_frequency_interval = None
    schema.repartition_swap = swap
    schema.repartition_pending = pending
    schema.repartition_rewrite = rewrite

    # The failure bookkeeping re-reads the claim to check it still owns the schema, so the mock has
    # to actually remember the token the activity just staked.
    def set_repartition_claim(claim: dict) -> bool:
        schema.repartition_claim = claim
        return True

    schema.set_repartition_claim.side_effect = set_repartition_claim
    # Same for the pending marker: the attempt is charged before the rewrite and refunded after, and
    # the refund only fires when it reads back the count it wrote.
    schema.set_repartition_pending.side_effect = lambda p: setattr(schema, "repartition_pending", p)
    return schema


class TestRepartitionActivityDeltaFolder:
    @pytest.mark.parametrize(
        "name, s3_folder_name, expected_resource_name",
        [
            ("public.posthog_externaldatajob", "posthog_externaldatajob", "posthog_externaldatajob"),
            ("stripe_charge", None, "stripe_charge"),
        ],
        ids=["folder_pinned_by_multi_schema_rename", "folder_derived_from_name"],
    )
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_repartitions_the_folder_the_pipeline_wrote_to(
        self,
        mock_schema_model: MagicMock,
        mock_job_model: MagicMock,
        mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture: MagicMock,
        name: str,
        s3_folder_name: str | None,
        expected_resource_name: str,
    ) -> None:
        schema = _schema(name=name, s3_folder_name=s3_folder_name)
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        assert mock_helper_cls.call_args.kwargs["resource_name"] == expected_resource_name
        assert mock_repartition.await_count == 1
        await_args = mock_repartition.await_args
        assert await_args is not None
        assert await_args.kwargs["table_ref"] is mock_helper_cls.return_value
        assert mock_job_model.objects.get.call_args.kwargs == {"id": JOB_ID}


class TestUserRewriteLimits:
    @pytest.mark.parametrize(
        "trigger_reason, limited",
        [("user", True), ("admin", False), ("proactive_threshold", False), ("oom_history", False)],
    )
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_only_a_customers_rewrite_is_limited(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture: MagicMock,
        trigger_reason: str,
        limited: bool,
    ) -> None:
        schema = _schema(
            name="contacts", s3_folder_name="contacts", pending={**PENDING_TARGET, "trigger_reason": trigger_reason}
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        assert mock_repartition.await_args is not None
        kwargs = mock_repartition.await_args.kwargs
        if limited:
            assert (kwargs["max_partitions"], kwargs["max_partition_bytes"]) == (
                MAX_USER_REWRITE_PARTITIONS,
                split_budget_bytes(schema),
            )
            assert isinstance(kwargs["max_partition_bytes"], int) and kwargs["max_partition_bytes"] > 0
        else:
            assert (kwargs["max_partitions"], kwargs["max_partition_bytes"]) == (None, None)


class TestJobContextBinding:
    """The import activity tags every captured exception with the sync's source/schema identity
    (`warehouse_sources_*` properties) via `bind_job_context`; this activity previously never called
    it, so an exception captured here (e.g. `RepartitionBudgetExceededError`) landed in error
    tracking with no way to attribute it to a connector, table, or sync mode."""

    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_activity_binds_source_and_schema_identity_for_captured_exceptions(
        self,
        mock_schema_model: MagicMock,
        mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture_event: MagicMock,
    ) -> None:
        schema = _schema(name="public.charges", s3_folder_name="charges")
        schema.source = MagicMock(source_type="Stripe")
        schema.sync_type = "incremental"
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_job_model.objects.get.return_value.pipeline_version = "v3"
        mock_repartition.return_value = {"outcome": "completed"}

        # Runs in a copied context so the ambient exception properties `bind_job_context` sets
        # don't leak into other tests sharing this interpreter thread.
        ctx = contextvars.copy_context()
        captured_props: dict = {}

        def _run() -> None:
            _maybe_repartition_table(
                RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
                MagicMock(),
            )
            captured_props.update(ambient_exception_properties())

        ctx.run(_run)

        assert captured_props["warehouse_sources_source_type"] == "Stripe"
        assert captured_props["warehouse_sources_schema_name"] == "public.charges"
        assert captured_props["warehouse_sources_sync_type"] == "incremental"
        assert captured_props["warehouse_sources_pipeline_version"] == "v3"
        assert captured_props["warehouse_sources_job_id"] == JOB_ID


NO_ACTIVITY_CONTEXT = object()


class TestRewriteDeadline:
    @parameterized.expand(
        [
            ("outside_an_activity", NO_ACTIVITY_CONTEXT, None),
            ("no_declared_timeout", None, None),
            ("timeout_shorter_than_the_margin", dt.timedelta(minutes=1), None),
            ("timeout_leaves_a_budget", dt.timedelta(hours=6), 22300.0),
        ]
    )
    def test_deadline_is_set_only_when_there_is_budget_to_derive(
        self, _name: str, timeout: object, expected: float | None
    ) -> None:
        info = MagicMock()
        info.start_to_close_timeout = timeout
        info_fn = (
            MagicMock(side_effect=RuntimeError("not in an activity context"))
            if timeout is NO_ACTIVITY_CONTEXT
            else MagicMock(return_value=info)
        )

        with patch(f"{MODULE}.activity.info", info_fn):
            assert _rewrite_deadline(1000.0) == expected

    def test_deadline_is_anchored_to_the_activity_start_not_now(self) -> None:
        # The deadline must be measured from when the activity began, because Temporal counts the
        # start_to_close_timeout from the same point. Time already spent before the rewrite starts
        # (log measurement on a fragmented table can run into minutes) has to shrink the rewrite's
        # window, not be handed to it on top of the full budget — otherwise the rewrite outlives the
        # timeout and Temporal kills it before it records an outcome.
        info = MagicMock()
        info.start_to_close_timeout = dt.timedelta(hours=6)
        with (
            patch(f"{MODULE}.activity.info", MagicMock(return_value=info)),
            # A later wall reading must not move the deadline: it depends only on the passed anchor.
            patch(f"{MODULE}.time", MagicMock(monotonic=MagicMock(return_value=9_999_999.0))),
        ):
            assert _rewrite_deadline(1000.0) == 22300.0


class TestRewriteSlice:
    @parameterized.expand(
        [
            ("one_sync_interval", dt.timedelta(hours=1), "proactive_threshold", {}, False, 3600.0),
            ("floor_for_frequent_syncs", dt.timedelta(minutes=5), "proactive_threshold", {}, False, 1800.0),
            ("no_schedule", None, "proactive_threshold", {}, False, None),
            ("slice_past_the_activity_budget", dt.timedelta(hours=24), "coarsening", {}, False, None),
            ("operator_target", dt.timedelta(hours=1), "admin", {}, False, None),
            ("slicing_disabled", dt.timedelta(hours=1), "proactive_threshold", {"slice_disabled": True}, False, None),
            ("imports_held_for_the_rewrite", dt.timedelta(hours=1), "proactive_threshold", {}, True, None),
        ]
    )
    def test_a_rewrite_runs_for_one_sync_interval_at_a_time(
        self,
        _name: str,
        interval: dt.timedelta | None,
        trigger_reason: str,
        pending_extra: dict,
        hold_enabled: bool,
        expected: float | None,
    ) -> None:
        schema = _schema(name="contacts", s3_folder_name="contacts")
        schema.sync_frequency_interval = interval
        with patch(f"{MODULE}.is_repartition_hold_enabled", return_value=hold_enabled):
            slice_seconds = _rewrite_slice_seconds(
                schema,
                {**PENDING_TARGET, **pending_extra},
                trigger_reason,
                activity_started=1000.0,
                deadline=22300.0,
                logger=MagicMock(),
            )
        assert slice_seconds == expected

    @patch(f"{MODULE}.is_repartition_hold_enabled", return_value=False)
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_rewrite_stopped_at_the_end_of_its_slice_lets_the_import_run(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        _mock_hold: MagicMock,
    ) -> None:
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={**PENDING_TARGET, "attempts": 1},
            rewrite={"rows_written": 50_000, "temp_uri": TEMP_URI},
        )
        schema.sync_frequency_interval = dt.timedelta(hours=1)
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = RepartitionSliceEndedError("paused", rows_written=180_000)

        ActivityEnvironment().run(
            _maybe_repartition_table,
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        assert schema.repartition_pending["attempts"] == 1
        skipped = [c.args[1] for c in mock_capture_event.call_args_list if c.args[0] == "warehouse_repartition_skipped"]
        assert [props["reason"] for props in skipped] == ["sync_slice_ended"]


class TestBudgetExhaustion:
    @parameterized.expand([("below_max", 0, False), ("reaching_max", 2, True)])
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_stalled_rewrite_burns_an_attempt_and_gives_up_with_a_cooldown(
        self,
        _name: str,
        prior_attempts: int,
        expect_give_up: bool,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # A rewrite that appended no rows this run (e.g. a resume that spent its whole budget skipping
        # to the checkpoint) is stuck, so budget exhaustion counts as a real failed attempt.
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={**PENDING_TARGET, "attempts": prior_attempts},
            rewrite={"rows_written": 12},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = RepartitionBudgetExceededError("out of budget", rows_written=0)

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        if expect_give_up:
            schema.clear_repartition_pending.assert_called_once()
            schema.stamp_last_repartition_at.assert_called_once()
            # Charged once, then the marker is cleared rather than re-armed at a higher count.
            assert schema.set_repartition_pending.call_count == 1
            # The rewrite checkpoint must be dropped too, or the next flag cycle would resume the same
            # doomed temp and the give-up would never take effect.
            schema.clear_repartition_rewrite.assert_called_once()
        else:
            assert schema.repartition_pending["attempts"] == prior_attempts + 1
            schema.clear_repartition_pending.assert_not_called()
            schema.stamp_last_repartition_at.assert_not_called()
            schema.clear_repartition_rewrite.assert_not_called()

    @parameterized.expand([("first_attempt", 0), ("last_attempt_before_give_up", 2)])
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_progressing_rewrite_resumes_without_burning_an_attempt(
        self,
        _name: str,
        prior_attempts: int,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # This attempt inherited a checkpoint and appended to it, so a table too large for one budget is
        # converging across runs. It must never give up — even at the last attempt before the cap — and
        # must reset the failure counter. The checkpoint's cumulative temp size sits far below an
        # earlier, longer attempt's high-water mark here, so judging progress by that cumulative size
        # would mislabel a converging rewrite as a stall.
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={**PENDING_TARGET, "attempts": prior_attempts, "rewrite_high_water": 5_000_000},
            rewrite={"rows_written": 230_000},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = RepartitionBudgetExceededError(
            "out of budget", rows_written=180_000, resumed_from=50_000
        )

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        schema.clear_repartition_pending.assert_not_called()
        schema.clear_repartition_rewrite.assert_not_called()
        schema.stamp_last_repartition_at.assert_not_called()
        updated = schema.set_repartition_pending.call_args.args[0]
        assert updated["attempts"] == 0
        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" not in emitted
        assert "warehouse_repartition_skipped" in emitted

    @parameterized.expand(
        [
            ("first_attempt", 0, False, WorkerShuttingDownError),
            ("last_attempt_before_give_up", 2, False, WorkerShuttingDownError),
            ("attempt_that_temporal_cancelled", 1, True, asyncio.CancelledError),
        ]
    )
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_stop_request_hands_the_repartition_off_without_burning_an_attempt(
        self,
        _name: str,
        prior_attempts: int,
        cancelled: bool,
        expected_error: type[BaseException],
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={**PENDING_TARGET, "attempts": prior_attempts},
            rewrite={"rows_written": 50_000, "temp_uri": TEMP_URI},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema

        async def rewrite_until_asked_to_stop(*, should_stop: Any, **_kwargs: Any) -> dict[str, Any]:
            async with asyncio.timeout(10):
                while not should_stop():
                    await asyncio.sleep(0.01)
            raise RepartitionStoppedError("stopped", rows_written=180_000)

        mock_repartition.side_effect = rewrite_until_asked_to_stop
        environment = ActivityEnvironment()
        if cancelled:
            environment.cancel()
        else:
            environment.worker_shutdown()

        with pytest.raises(expected_error):
            environment.run(
                _maybe_repartition_table,
                RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
                MagicMock(),
            )

        # The charge is released, so the retry that continues the rewrite is not judged as the retry
        # of a killed attempt, and the cap counts only the attempts that failed.
        assert schema.repartition_pending["attempts"] == prior_attempts
        assert schema.repartition_pending["charged_job_id"] is None
        schema.clear_repartition_pending.assert_not_called()
        schema.clear_repartition_rewrite.assert_not_called()
        schema.stamp_last_repartition_at.assert_not_called()
        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" not in emitted
        mock_capture_exception.assert_not_called()

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_first_over_budget_attempt_that_checkpoints_is_progress_not_a_failure(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        # The first over-budget attempt on a large table inherits no checkpoint, so resumed_from is 0,
        # but it persisted a fresh checkpoint the next run resumes from. That is forward progress, not
        # the treadmill the cap exists to stop: it must not emit a failure event, report to error
        # tracking, or burn an attempt (had_prior_checkpoint distinguishes it from a discarding restart).
        schema = _schema(name="public.usages", s3_folder_name="usages", pending={**PENDING_TARGET, "attempts": 0})
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = RepartitionBudgetExceededError(
            "out of budget", rows_written=162_000_000, resumed_from=0, had_prior_checkpoint=False, checkpoint_saved=True
        )

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" not in emitted
        mock_capture_exception.assert_not_called()
        schema.clear_repartition_pending.assert_not_called()
        schema.stamp_last_repartition_at.assert_not_called()
        assert schema.set_repartition_pending.call_args.args[0]["attempts"] == 0

    @parameterized.expand([("below_max", 0, False), ("reaching_max", 2, True)])
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_restarted_rewrite_burns_an_attempt_however_many_rows_it_wrote(
        self,
        _name: str,
        prior_attempts: int,
        expect_give_up: bool,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # This attempt inherited nothing because the resume path discarded a checkpoint that existed at
        # its start, so it re-streamed from row 0 and covered ground the last attempt already covered. It
        # writes 230M rows doing it, which clears any "did this attempt write anything" test and resets
        # the failure counter. Three schemas looped that way for six weeks, each burning a full budget
        # per run and converging on nothing, because the cap could never count to three.
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={**PENDING_TARGET, "attempts": prior_attempts},
            rewrite={"rows_written": 230_000_000},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = RepartitionBudgetExceededError(
            "out of budget", rows_written=230_000_000, resumed_from=0, had_prior_checkpoint=True, checkpoint_saved=True
        )

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        if expect_give_up:
            schema.clear_repartition_pending.assert_called_once()
            schema.clear_repartition_rewrite.assert_called_once()
        else:
            assert schema.set_repartition_pending.call_args.args[0]["attempts"] == prior_attempts + 1

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_staged_swap_is_resumed_even_after_attempts_are_spent(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # A worker can die inside the swap after recording the ready marker, leaving temp the source of
        # truth and live possibly already deleted, with the pending marker still carrying the spent
        # count. The attempt cap must not abandon that swap: giving up clears the marker and disarms the
        # missing-live recovery, so the swap is driven to completion (resumed) instead. The rewrite
        # already ran, so this recovery must also not be charged against the cap.
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={**PENDING_TARGET, "attempts": MAX_REPARTITION_ATTEMPTS},
            swap={"state": "ready"},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        assert mock_repartition.await_count == 1
        schema.clear_repartition_swap.assert_not_called()
        schema.set_repartition_pending.assert_not_called()
        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" not in emitted

    @parameterized.expand([("live_unreadable",), ("no_delta_table",)])
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_skipped_rewrite_does_not_consume_an_attempt(
        self,
        reason: str,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # A rewrite queued on a table whose delta log is unreadable (an OOM-crashed merge) returns a
        # skip every run until the import activity's revive heals it, and the skip leaves the pending
        # marker set for a later run. The attempt is charged up front, so a skip must refund it: three
        # banked skips would otherwise spend the whole cap without a rewrite ever running, and the next
        # run would give up and discard the queued rewrite.
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={**PENDING_TARGET, "attempts": 0},
        )
        # Let charge/refund round-trip through the marker so the net attempt count is observable.
        schema.set_repartition_pending.side_effect = lambda p: setattr(schema, "repartition_pending", p)
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "skipped", "reason": reason}

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        assert schema.repartition_pending["attempts"] == 0
        schema.clear_repartition_pending.assert_not_called()


class TestKilledAttemptRetry:
    @parameterized.expand(
        [
            ("checkpoint_stood_still", 39097, TEMP_URI, 39097, TEMP_URI, False),
            ("checkpoint_advanced", 39097, TEMP_URI, 12, TEMP_URI, True),
            ("rewrite_restarted_and_wrote_rows", 12, OTHER_TEMP_URI, 39097, TEMP_URI, True),
            ("rewrite_restarted_and_wrote_nothing", 0, None, 39097, TEMP_URI, False),
        ]
    )
    @patch(f"{MODULE}.current_activity_attempt", return_value=2)
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_retry_reruns_the_rewrite_only_when_the_dead_attempt_advanced_it(
        self,
        _name: str,
        checkpoint_rows: int,
        checkpoint_temp_uri: str | None,
        started_from: int,
        started_temp_uri: str,
        expect_rewrite: bool,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        _mock_attempt: MagicMock,
    ) -> None:
        # Temporal retries the activity only for an attempt that recorded no outcome, and a charge
        # still outstanding means it was killed outright rather than re-raised deliberately. Running
        # the same rewrite again holds the sync for another activity budget and dies in the same
        # place, so it is worth doing only while the checkpoint keeps moving. A restart is the case
        # the row count alone gets wrong: the dead attempt rebuilt from row 0, so its checkpoint
        # reads below the stamp however many rows it committed.
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={
                **PENDING_TARGET,
                "attempts": 1,
                "charged_job_id": JOB_ID,
                "attempt_rows": started_from,
                "attempt_rewrite_id": started_temp_uri,
            },
            rewrite={"rows_written": checkpoint_rows, "temp_uri": checkpoint_temp_uri},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed", "row_count": 101633}

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        if expect_rewrite:
            mock_repartition.assert_awaited_once()
            # Recorded for the next retry, which can only judge this attempt against where it began.
            assert schema.repartition_pending["attempt_rows"] == checkpoint_rows
            # The run's own stamp belongs to the charge, so a retry must never move it on.
            assert schema.repartition_pending.get("run_rows") is None
        else:
            mock_repartition.assert_not_awaited()
            skipped = [
                c.args[1] for c in mock_capture_event.call_args_list if c.args[0] == "warehouse_repartition_skipped"
            ]
            assert len(skipped) == 1
            assert skipped[0]["reason"] == "attempt_killed_without_progress"
            assert skipped[0]["terminal"] is False
            assert "warehouse_repartition_started" not in emitted
            # The sync already paid for the attempt that died; standing down must not charge again.
            assert schema.repartition_pending["attempts"] == 1
            # A retry also starts for a predecessor that is only heartbeat-timed-out and still
            # running, so standing down has to rotate the claim that fences it out of the swap.
            schema.set_repartition_claim.assert_called_once()

    @parameterized.expand(
        [
            ("checkpoint_advanced", 488925, TEMP_URI, 301744, None, True),
            ("checkpoint_stood_still", 488925, TEMP_URI, 488925, None, False),
            ("no_recorded_start", 488925, TEMP_URI, None, None, False),
            ("run_advanced_though_its_last_retry_did_not", 488925, TEMP_URI, 488925, 301744, True),
            ("run_restarted_the_rewrite_and_wrote_rows", 301744, OTHER_TEMP_URI, 488925, 488925, True),
            ("run_restarted_the_rewrite_and_wrote_nothing", 0, None, 488925, 488925, False),
        ]
    )
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_the_cap_gives_up_only_on_a_rewrite_that_stopped_advancing(
        self,
        _name: str,
        checkpoint_rows: int,
        checkpoint_temp_uri: str | None,
        started_from: int | None,
        run_started_from: int | None,
        expect_resume: bool,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # A hard-killed attempt records no outcome; only its checkpoint can prove progress. The cap
        # counts sync runs, so a run that advanced the rewrite and then spent its last retry dying
        # on arrival still converged and must keep the table. The sync's own merge invalidates the
        # checkpoint often enough that a run routinely rebuilds from row 0, and the rebuilt
        # checkpoint reads below the stamp even when the run committed a large prefix.
        pending = {
            **PENDING_TARGET,
            "trigger_reason": "coarsening",
            "attempts": MAX_REPARTITION_ATTEMPTS,
            "charged_job_id": str(uuid.uuid4()),
            "attempt_rows": started_from,
            "attempt_rewrite_id": TEMP_URI,
        }
        if run_started_from is not None:
            pending["run_rows"] = run_started_from
            pending["run_rewrite_id"] = TEMP_URI
        schema = _schema(
            name="public.deals",
            s3_folder_name="deals",
            pending=pending,
            rewrite={"rows_written": checkpoint_rows, "temp_uri": checkpoint_temp_uri},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        if expect_resume:
            mock_repartition.assert_awaited_once()
            assert "warehouse_repartition_failed" not in emitted
            assert schema.set_repartition_pending.call_args_list[0].args[0]["attempts"] == 0
            schema.clear_repartition_rewrite.assert_not_called()
        else:
            mock_repartition.assert_not_awaited()
            failed = [
                c.args[1] for c in mock_capture_event.call_args_list if c.args[0] == "warehouse_repartition_failed"
            ]
            assert len(failed) == 1
            assert failed[0]["final"] is True
            assert failed[0]["error_type"] == "RepartitionAttemptsExhausted"
            schema.abandon_repartition_if_claimed.assert_called_once()

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_run_handed_off_mid_rewrite_is_judged_from_where_it_began(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # A worker shutdown hands the rewrite off at a commit and refunds the charge, and the run's next
        # retry charges again. If that recharge re-stamps where the run began, a run that advanced the
        # rewrite for hours and then lost one retry to a kill reads as stalled, and the cap abandons it.
        schema = _schema(
            name="public.deals",
            s3_folder_name="deals",
            pending={**PENDING_TARGET, "attempts": MAX_REPARTITION_ATTEMPTS - 1},
            rewrite={"rows_written": 301744, "temp_uri": TEMP_URI},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        run = RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID)

        async def advance_then_hand_off(*, should_stop: Any, **_kwargs: Any) -> dict[str, Any]:
            schema.repartition_rewrite = {"rows_written": 488925, "temp_uri": TEMP_URI}
            async with asyncio.timeout(10):
                while not should_stop():
                    await asyncio.sleep(0.01)
            raise RepartitionStoppedError("stopped", rows_written=187181)

        mock_repartition.side_effect = advance_then_hand_off
        environment = ActivityEnvironment()
        environment.worker_shutdown()
        with pytest.raises(WorkerShuttingDownError):
            environment.run(_maybe_repartition_table, run, MagicMock())

        # The retry charges again and then dies without committing, which leaves the marker as it is.
        mock_repartition.side_effect = None
        mock_repartition.return_value = {"outcome": "completed"}
        _maybe_repartition_table(run, MagicMock())
        assert schema.repartition_pending["attempts"] == MAX_REPARTITION_ATTEMPTS

        _maybe_repartition_table(
            RepartitionActivityInputs(
                team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=str(uuid.uuid4()), source_id=SOURCE_ID
            ),
            MagicMock(),
        )

        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" not in emitted
        schema.abandon_repartition_if_claimed.assert_not_called()
        assert mock_repartition.await_count == 3

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_the_cap_does_not_discard_a_swap_staged_while_it_was_deciding(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # Every attempt that spends the cap died without recording an outcome, and a heartbeat-timed-out
        # one keeps running meanwhile: it can stage a swap between the markers being read and the cap
        # being weighed. Giving up there writes back the whole stale config, so the swap marker — which
        # says what scheme the data on disk now carries, and holds this schema's imports until it
        # resolves — would be erased and the next merge would run against settings that no longer
        # describe the table.
        schema = _schema(
            name="public.deals",
            s3_folder_name="deals",
            pending={
                **PENDING_TARGET,
                "trigger_reason": "coarsening",
                "attempts": MAX_REPARTITION_ATTEMPTS,
                "charged_job_id": str(uuid.uuid4()),
                "attempt_rows": 488925,
                "run_rows": 488925,
            },
            rewrite={"rows_written": 488925},
        )
        staged_swap = {
            "state": "ready",
            "temp_uri": "s3://bucket/deals__repartitioned",
            "live_uri": "s3://bucket/deals",
        }
        schema.refresh_from_db.side_effect = lambda **_: setattr(schema, "repartition_swap", staged_swap)
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" not in emitted
        schema.clear_repartition_swap.assert_not_called()
        schema.clear_repartition_pending.assert_not_called()
        # The swap is driven to completion instead of being abandoned at the cap.
        mock_repartition.assert_awaited_once()


class TestTransientObjectStoreFailure:
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_bare_nosuchkey_stands_down_without_burning_an_attempt(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        _mock_capture_exception: MagicMock,
    ) -> None:
        # A pathless S3 NoSuchKey from an s3fs purge/swap op that raced a concurrent delete is a
        # transient object-store blip, not a repartition bug: it must not emit a failure event or
        # consume one of the table's finite attempts, so the next sync simply retries.
        schema = _schema(name="public.usages", s3_folder_name="usages", pending={**PENDING_TARGET, "attempts": 0})
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = FileNotFoundError("The specified key does not exist.")

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" not in emitted
        # Charged before the rewrite and refunded here, so the net cost is zero.
        assert schema.repartition_pending["attempts"] == 0
        schema.clear_repartition_pending.assert_not_called()

    @parameterized.expand(
        [
            (
                "pgbouncer_login_retry",
                OperationalError(
                    "server login has been failing, cached error: server conn crashed? (server_login_retry)"
                ),
            ),
            ("interface_error", InterfaceError("connection already closed")),
            # A primary-DB failover routes a rewrite write onto a read-only standby mid-run: psycopg
            # raises ReadOnlySqlTransaction (25006), wrapped by Django as InternalError. It clears on
            # the next sync, so it must stand down like the other infra blips, not burn an attempt.
            ("read_only_transaction_failover", _read_only_transaction_error()),
        ]
    )
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_db_connection_drop_stands_down_without_reporting_to_error_tracking(
        self,
        _name: str,
        error: Exception,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        # A pgbouncer login-retry cooldown or a dropped pooled connection mid-rewrite is infra noise
        # nobody can act on, not a repartition bug — it must not trip a fresh error-tracking issue.
        # The transient metric and the skipped event's reason already carry the visibility.
        schema = _schema(name="public.usages", s3_folder_name="usages", pending={**PENDING_TARGET, "attempts": 0})
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = error

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        mock_capture_exception.assert_not_called()
        skip_calls = [c for c in mock_capture_event.call_args_list if c.args[0] == "warehouse_repartition_skipped"]
        assert any(c.args[1].get("reason") == "transient_infra_error" for c in skip_calls)

    @parameterized.expand(
        [
            (
                "s3_permission_error",
                # s3fs raises a bare PermissionError for a transient credential-resolution race
                # against our own data-warehouse bucket.
                PermissionError("Access Denied"),
            ),
            (
                "generic_s3_timeout",
                # delta-rs's Rust object_store crate raises a bare OSError with a "Generic S3 error"
                # prefix for a PUT that timed out reaching our own data-warehouse bucket — the same
                # blip `is_transient_maintenance_error` already recognizes for the maintenance path.
                OSError(
                    "Generic S3 error: Error performing PUT https://s3.example.com/bucket/path/_delta_log/"
                    "00000000000000000143.json in 30.001s - HTTP error: error sending request: operation timed out"
                ),
            ),
        ]
    )
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_object_store_blip_stands_down_without_burning_an_attempt(
        self,
        _name: str,
        error: Exception,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        # Each of these must stand down like the other infra blips, not burn an attempt or report a
        # failure — otherwise a flagged table loses its whole retry budget to a self-healing blip and
        # is abandoned at the cap.
        schema = _schema(name="public.usages", s3_folder_name="usages", pending={**PENDING_TARGET, "attempts": 0})
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = error

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        mock_capture_exception.assert_not_called()
        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" not in emitted
        # Charged before the rewrite and refunded on stand-down, so the retry budget is untouched.
        assert schema.repartition_pending["attempts"] == 0
        skip_calls = [c for c in mock_capture_event.call_args_list if c.args[0] == "warehouse_repartition_skipped"]
        assert any(c.args[1].get("reason") == "transient_infra_error" for c in skip_calls)

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_database_blip_after_the_swap_is_reported_not_shrugged_off(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        # The counterpart to the two cases above: the same class of database error, but raised once the
        # swap has already re-bucketed the data in S3. Standing down there leaves the schema row
        # describing a layout the table no longer has, and the merge that runs next in this very sync
        # inserts every fetched row instead of upserting it. It has to be a reported failure.
        # Spent attempts as well, so giving up is on the table: that is the one path that used to
        # clear the marker, and clearing it is what would release the imports.
        schema = _schema(
            name="public.usages",
            s3_folder_name="usages",
            pending={**PENDING_TARGET, "attempts": MAX_REPARTITION_ATTEMPTS - 1},
            swap={"state": "ready", "target": PENDING_TARGET},
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = RepartitionSchemePersistError(
            "the swap landed but the new scheme could not be saved: server conn crashed?"
        )

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        mock_capture_exception.assert_called_once()
        emitted = [c.args[0] for c in mock_capture_event.call_args_list]
        assert "warehouse_repartition_failed" in emitted
        schema.clear_repartition_pending.assert_called_once()
        # The marker records the staged scheme and holds this schema's imports; dropping it would let
        # the next sync merge against settings that no longer describe the data.
        schema.clear_repartition_swap.assert_not_called()

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_native_panic_is_recorded_instead_of_escaping(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture_event: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        # The rust side of the delta stack panics on tables whose log is large enough to overflow an
        # arrow offset, and pyo3 raises that as a BaseException. Escaping the activity records no
        # outcome, so the attempt is charged but never reported and the table ends up abandoned with
        # an error carrying none of the panic's detail. The panic repeats on every read of the same
        # table, so failing the activity only delays the sync that runs fine on the old layout.
        schema = _schema(name="public.usages", s3_folder_name="usages")
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = _panic_exception("byte array offset overflow")

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        mock_capture_exception.assert_called_once()
        failed = [c.args[1] for c in mock_capture_event.call_args_list if c.args[0] == "warehouse_repartition_failed"]
        assert len(failed) == 1
        assert failed[0]["error_type"] == "PanicException"
        assert "byte array offset overflow" in failed[0]["error_message"]
        assert schema.repartition_pending["attempts"] == 1

    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_worker_shutdown_still_propagates(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture_event: MagicMock,
    ) -> None:
        # The panic branch must not swallow the rest of the BaseException hierarchy: a worker being
        # torn down has to keep unwinding, or a rewrite Temporal is about to reschedule is reported
        # as a failure.
        schema = _schema(name="public.usages", s3_folder_name="usages")
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            _maybe_repartition_table(
                RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
                MagicMock(),
            )


class TestEarlyFetchTransientInfraError:
    """A DB error fetching the schema or job, before any claim is staked or attempt charged, must
    stand down like the rewrite's own transient-infra handling instead of escaping to error
    tracking. `retry_on_db_connection_drop`'s built-in retry only clears a stale pooled
    connection; it does nothing for e.g. the worker running out of file descriptors, so the same
    error resurfaces on the retry and previously propagated all the way to error tracking."""

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_transient_db_error_fetching_schema_stands_down(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        mock_schema_model.DoesNotExist = ExternalDataSchema.DoesNotExist
        mock_schema_model.objects.select_related.return_value.get.side_effect = OperationalError(
            "[Errno 24] Too many open files"
        )

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        mock_capture_exception.assert_not_called()

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_non_transient_error_fetching_schema_still_raises(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        # Guards against overbroadening the stand-down: a real bug fetching the schema must still
        # surface, not be silently swallowed alongside the transient case above.
        mock_schema_model.DoesNotExist = ExternalDataSchema.DoesNotExist
        mock_schema_model.objects.select_related.return_value.get.side_effect = ValueError("boom")

        with pytest.raises(ValueError):
            _maybe_repartition_table(
                RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
                MagicMock(),
            )
        mock_capture_exception.assert_not_called()

    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_transient_db_error_fetching_job_stands_down(
        self,
        mock_schema_model: MagicMock,
        mock_job_model: MagicMock,
        mock_capture_exception: MagicMock,
    ) -> None:
        schema = _schema(name="public.usages", s3_folder_name="usages")
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_job_model.DoesNotExist = ExternalDataJob.DoesNotExist
        mock_job_model.objects.get.side_effect = OperationalError("[Errno 24] Too many open files")

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        mock_capture_exception.assert_not_called()


class TestRepartitionActivityHasWork:
    @parameterized.expand(
        [
            (
                "revive_pending_stands_down",
                {"delta_revive_required": {"at": "x"}},
                PENDING_TARGET,
                None,
                False,
                False,
            ),
            ("queued_rewrite", {}, PENDING_TARGET, None, True, True),
            ("staged_swap", {}, None, {"state": "ready"}, True, True),
            ("nothing_queued_measures_the_table", {}, None, None, False, True),
            ("current_measurement_skips_the_read", {}, None, None, True, False),
            ("a_failed_check_measures_the_table", {}, None, None, OperationalError("server closed"), True),
            ("cdc_never_measures", {"sync_type": ExternalDataSchema.SyncType.CDC}, None, None, False, False),
        ]
    )
    def test_matches_the_activitys_own_fast_path(
        self,
        _name: str,
        overrides: dict[str, Any],
        pending: dict[str, Any] | None,
        swap: dict[str, Any] | None,
        measurement_holds: bool | Exception,
        expected: bool,
    ) -> None:
        # The workflow skips scheduling the activity on this answer, so a False here for a table the
        # activity would have rewritten or measured silently stops that table repartitioning.
        schema = _schema(name="public.usages", s3_folder_name="usages", pending=pending, swap=swap)
        schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        for attribute, value in overrides.items():
            setattr(schema, attribute, value)

        with patch(
            f"{CONTROLLER_MODULE}.pre_extraction_measurement_is_redundant",
            side_effect=measurement_holds if isinstance(measurement_holds, Exception) else None,
            return_value=measurement_holds,
        ):
            assert repartition_activity_has_work(schema, MagicMock()) is expected


_COMPLETED = ExternalDataJob.Status.COMPLETED
_FAILED = ExternalDataJob.Status.FAILED
_RUNNING = ExternalDataJob.Status.RUNNING


def _measurement(job_id: str, phase: str = "post_load", healthy: bool = True) -> dict[str, Any]:
    return {"job_id": job_id, "phase": phase, "healthy": healthy}


class TestPartitionMeasurementHolds:
    @parameterized.expand(
        [
            # (name, measurement, earlier jobs newest first as (id, status, rows synced), holds)
            ("previous_job_measured_after_its_load", _measurement("p"), [("p", _COMPLETED, 500)], True),
            ("no_measurement_recorded", None, [("p", _COMPLETED, 500)], False),
            ("measurement_from_before_this_gate_existed", {"job_id": "p"}, [("p", _COMPLETED, 500)], False),
            ("over_budget_measurement", _measurement("p", healthy=False), [("p", _COMPLETED, 500)], False),
            ("no_earlier_job", _measurement("p"), [], False),
            # A merge that runs out of memory fails its job, and that table must be measured on disk.
            ("previous_job_failed", _measurement("p"), [("p", _FAILED, 500)], False),
            ("previous_job_still_running", _measurement("p"), [("p", _RUNNING, 500)], False),
            (
                "a_failed_job_after_the_measurement",
                _measurement("p"),
                [("n", _FAILED, 0), ("p", _COMPLETED, 500)],
                False,
            ),
            # The previous job wrote rows but recorded no measurement, so the table changed since.
            ("a_later_job_wrote_rows", _measurement("p"), [("n", _COMPLETED, 3), ("p", _COMPLETED, 500)], False),
            (
                "a_later_job_has_an_unknown_row_count",
                _measurement("p"),
                [("n", _COMPLETED, None), ("p", _COMPLETED, 5)],
                False,
            ),
            (
                "later_jobs_wrote_nothing",
                _measurement("p"),
                [("n", _COMPLETED, 0), ("m", _COMPLETED, 0), ("p", _COMPLETED, 500)],
                True,
            ),
            ("measured_before_a_run_with_no_rows", _measurement("p", "pre_extraction"), [("p", _COMPLETED, 0)], True),
            (
                "measured_before_a_run_that_wrote_rows",
                _measurement("p", "pre_extraction"),
                [("p", _COMPLETED, 500)],
                False,
            ),
            (
                "measuring_job_is_out_of_the_window",
                _measurement("p"),
                [("n", _COMPLETED, 0), ("m", _COMPLETED, 0)],
                False,
            ),
        ]
    )
    def test_holds(
        self,
        _name: str,
        measurement: dict[str, Any] | None,
        earlier_jobs: list[tuple[str, str, int | None]],
        holds: bool,
    ) -> None:
        assert partition_measurement_holds(measurement, earlier_jobs) is holds


class TestPreExtractionMeasurementGate:
    @parameterized.expand(
        [
            # (name, gate result or the error it raises, pending target, the table is read on disk)
            ("current_measurement_skips_the_read", True, None, False),
            ("stale_measurement_reads_the_table", False, None, True),
            ("a_failed_check_reads_the_table", OperationalError("server closed the connection"), None, True),
        ]
    )
    @patch(f"{MODULE}._maybe_flag_pre_extraction", return_value=None)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_on_disk_read(
        self,
        _name: str,
        gate: bool | Exception,
        pending: dict[str, Any] | None,
        expect_read: bool,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_table_ref: MagicMock,
        mock_measure: MagicMock,
    ) -> None:
        schema = _schema(name="stripe_charge", s3_folder_name=None, pending=pending)
        schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_schema_model.SyncType = ExternalDataSchema.SyncType

        with patch(
            f"{MODULE}.pre_extraction_measurement_is_redundant",
            side_effect=gate if isinstance(gate, Exception) else None,
            return_value=gate,
        ):
            _maybe_repartition_table(
                RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
                MagicMock(),
            )

        assert mock_measure.call_count == int(expect_read)

    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_queued_rewrite_runs_whatever_the_measurement_says(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_table_ref: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture: MagicMock,
    ) -> None:
        schema = _schema(name="stripe_charge", s3_folder_name=None)
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}

        with patch(f"{MODULE}.pre_extraction_measurement_is_redundant", return_value=True) as gate:
            _maybe_repartition_table(
                RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
                MagicMock(),
            )

        gate.assert_not_called()
        assert mock_repartition.await_count == 1


class TestMaybeFlagPreExtraction:
    @parameterized.expand(
        [
            (
                "generic_s3_error",
                "Generic S3 error: Error getting list response body: HTTP error: "
                "request or response body error: operation timed out",
            ),
            (
                "credential_provider_timeout",
                "Operation not supported: an error occurred while loading credentials: "
                "dispatch failure: timeout: client error (Connect): HTTP connect timeout occurred: timed out",
            ),
        ]
    )
    @patch(f"{MODULE}.capture_exception")
    def test_transient_object_store_error_is_not_reported(
        self, _name: str, message: str, mock_capture: MagicMock
    ) -> None:
        # `get_delta_table` never lets the raw OSError/DeltaError escape for a recognized transient
        # blip — it re-raises `TransientObjectStoreError` instead (see `_capture_unless_transient`).
        # Mocking the raw error here would miss the exact bug this test guards: a caller re-running
        # `is_transient_object_store_error` on the wrapper it actually receives, not on the original.
        schema = _schema(name="stripe_charge", s3_folder_name=None)
        helper = MagicMock()
        helper.get_delta_table = AsyncMock(side_effect=TransientObjectStoreError(message))

        result = _maybe_flag_pre_extraction(schema, MagicMock(), helper, MagicMock())

        assert result is None
        mock_capture.assert_not_called()

    @parameterized.expand(
        [
            ("operational_error", OperationalError("consuming input failed: server closed the connection")),
            ("interface_error", InterfaceError("connection already closed")),
        ]
    )
    @patch(f"{MODULE}.capture_exception")
    def test_transient_db_connection_drop_is_not_reported(
        self, _name: str, error: Exception, mock_capture: MagicMock
    ) -> None:
        # `get_delta_table` resolves `job.folder_path()` on a pooled app-DB connection (see
        # `DeltaTableRef._get_delta_table_uri`), which can raise these on a stale pooled connection —
        # not the object-store errors `is_transient_object_store_error` alone would catch.
        schema = _schema(name="stripe_charge", s3_folder_name=None)
        helper = MagicMock()
        helper.get_delta_table = AsyncMock(side_effect=error)

        result = _maybe_flag_pre_extraction(schema, MagicMock(), helper, MagicMock())

        assert result is None
        mock_capture.assert_not_called()

    @patch(f"{MODULE}.capture_exception")
    def test_non_transient_error_is_still_reported(self, mock_capture: MagicMock) -> None:
        schema = _schema(name="stripe_charge", s3_folder_name=None)
        helper = MagicMock()
        error = ValueError("unexpected schema drift")
        helper.get_delta_table = AsyncMock(side_effect=error)

        result = _maybe_flag_pre_extraction(schema, MagicMock(), helper, MagicMock())

        assert result is None
        mock_capture.assert_called_once_with(error)


class TestFullRefreshDeferral:
    @patch(f"{MODULE}.defer_repartition_to_full_refresh", new_callable=AsyncMock)
    def test_rejected_claim_stops_before_storage_work(self, mock_defer: AsyncMock) -> None:
        schema = _schema(name="contacts", s3_folder_name="contacts")
        schema.set_repartition_claim.side_effect = None
        schema.set_repartition_claim.return_value = False

        _defer_to_full_refresh(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            schema,
            MagicMock(),
            MagicMock(),
            "proactive_threshold",
            MagicMock(),
        )

        mock_defer.assert_not_awaited()

    @patch(f"{MODULE}.defer_repartition_to_full_refresh", new_callable=AsyncMock)
    def test_wrapped_cancellation_is_propagated(self, mock_defer: AsyncMock) -> None:
        wrapped_cancelled_error = type("CancelledError", (Exception,), {})
        mock_defer.side_effect = wrapped_cancelled_error()

        with pytest.raises(wrapped_cancelled_error):
            _defer_to_full_refresh(
                RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
                _schema(name="contacts", s3_folder_name="contacts"),
                MagicMock(),
                MagicMock(),
                "proactive_threshold",
                MagicMock(),
            )

    @pytest.mark.parametrize(
        "sync_type, swap, swap_after_refresh, expect_deferred",
        [
            ("full_refresh", None, None, True),
            ("incremental", None, None, False),
            ("append", None, None, False),
            ("full_refresh", {"state": "ready", "temp_uri": TEMP_URI}, None, False),
            ("full_refresh", None, {"state": "ready", "temp_uri": TEMP_URI}, False),
        ],
        ids=[
            "full_refresh_defers",
            "incremental_rewrites",
            "append_rewrites",
            "staged_swap_still_completes",
            "swap_staged_during_evaluation_still_completes",
        ],
    )
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.defer_repartition_to_full_refresh", new_callable=AsyncMock)
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_full_refresh_table_takes_its_new_scheme_from_the_next_sync(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        mock_defer: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture: MagicMock,
        sync_type: str,
        swap: dict | None,
        swap_after_refresh: dict | None,
        expect_deferred: bool,
    ) -> None:
        # The next full refresh deletes the table and writes it again, so a rewrite only copies rows
        # that sync throws away, and the sync moves the live version under any checkpoint it saves.
        mock_schema_model.SyncType.FULL_REFRESH = "full_refresh"
        pending = ADMIN_TARGET if sync_type == "append" else PENDING_TARGET
        schema = _schema(name="contacts", s3_folder_name="contacts", pending=pending, swap=swap)
        schema.sync_type = sync_type
        schema.is_append = sync_type == "append"
        if swap_after_refresh is not None:
            schema.refresh_from_db.side_effect = lambda **_kwargs: setattr(
                schema, "repartition_swap", swap_after_refresh
            )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}
        mock_defer.return_value = {"outcome": "deferred", "reason": "full_refresh_rewrites_the_table"}

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        assert mock_defer.await_count == (1 if expect_deferred else 0)
        assert mock_repartition.await_count == (0 if expect_deferred else 1)
        if expect_deferred:
            await_args = mock_defer.await_args
            assert await_args is not None
            assert await_args.kwargs["target"].partition_format == PENDING_TARGET["partition_format"]
            # A fresh claim fences out a rewrite attempt that may still be running as a zombie.
            schema.set_repartition_claim.assert_called_once()
            assert mock_capture.call_args.args[0] == "warehouse_repartition_skipped"


def _reset_schema(
    *,
    sync_type: str = "incremental",
    config_reset: bool = False,
    pending: dict | None = PENDING_TARGET,
    swap: dict | None = None,
    rewrite: dict | None = None,
    initial_sync_complete: bool = True,
) -> MagicMock:
    schema = _schema(name="contacts", s3_folder_name="contacts", pending=pending, swap=swap, rewrite=rewrite)
    schema.sync_type = sync_type
    schema.is_append = sync_type == "append"
    schema.is_webhook = sync_type == "webhook"
    schema.sync_type_config = {"reset_pipeline": True} if config_reset else {}
    schema.initial_sync_complete = initial_sync_complete
    return schema


class TestResetDeferral:
    @pytest.mark.parametrize(
        "sync_type, config_reset, workflow_reset, swap, expect_rewrite",
        [
            ("incremental", True, None, None, False),
            ("append", True, None, None, False),
            ("incremental", False, True, None, False),
            ("incremental", False, None, None, True),
            ("incremental", True, False, None, True),
            ("webhook", True, None, None, True),
            ("incremental", True, None, {"state": "ready", "temp_uri": TEMP_URI}, True),
        ],
        ids=[
            "reset_in_schema_config_defers",
            "reset_of_an_append_table_defers",
            "reset_in_workflow_input_defers",
            "no_reset_rewrites",
            "workflow_input_overrules_the_schema_config",
            "webhook_reset_keeps_the_table_so_rewrites",
            "staged_swap_still_completes",
        ],
    )
    @patch(f"{MODULE}.clear_repartition_checkpoint_if_claimed")
    @patch(f"{MODULE}.release_repartition_hold_if_claimed")
    @patch(f"{MODULE}.purge_abandoned_rewrite_temp", new_callable=AsyncMock)
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.defer_repartition_to_full_refresh", new_callable=AsyncMock)
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_table_that_the_import_replaces_is_not_rewritten(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        mock_defer_full_refresh: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture: MagicMock,
        mock_purge: AsyncMock,
        _mock_release: MagicMock,
        mock_clear_checkpoint: MagicMock,
        sync_type: str,
        config_reset: bool,
        workflow_reset: bool | None,
        swap: dict | None,
        expect_rewrite: bool,
    ) -> None:
        mock_schema_model.SyncType.FULL_REFRESH = "full_refresh"
        pending = ADMIN_TARGET if sync_type == "append" else PENDING_TARGET
        schema = _reset_schema(
            sync_type=sync_type, config_reset=config_reset, pending=pending, swap=swap, rewrite=dict(CHECKPOINT)
        )
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}
        mock_purge.return_value = True

        _maybe_repartition_table(
            RepartitionActivityInputs(
                team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID, reset_pipeline=workflow_reset
            ),
            MagicMock(),
        )

        assert mock_repartition.await_count == (1 if expect_rewrite else 0)
        mock_defer_full_refresh.assert_not_awaited()
        if expect_rewrite:
            mock_purge.assert_not_awaited()
            return
        # The queued target stays for the reset to write, and for a later rewrite if no reset happens.
        assert schema.repartition_pending == pending
        schema.set_repartition_pending.assert_not_called()
        schema.clear_repartition_pending.assert_not_called()
        schema.stamp_last_repartition_at.assert_not_called()
        schema.set_repartition_claim.assert_called_once()
        assert mock_purge.await_args is not None
        assert mock_purge.await_args.args[2] == TEMP_URI
        assert mock_clear_checkpoint.call_args.kwargs["temp_uri"] == TEMP_URI
        assert mock_capture.call_args.args[0] == "warehouse_repartition_skipped"
        assert mock_capture.call_args.args[1]["reason"] == "reset_replaces_the_table"

    @patch(f"{MODULE}.release_repartition_hold_if_claimed")
    @patch(f"{MODULE}.purge_abandoned_rewrite_temp", new_callable=AsyncMock)
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_an_automatic_split_on_an_append_table_is_dropped_before_a_reset_can_write_it(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        mock_capture: MagicMock,
        mock_purge: AsyncMock,
        _mock_release: MagicMock,
    ) -> None:
        mock_schema_model.SyncType.FULL_REFRESH = "full_refresh"
        schema = _reset_schema(sync_type="append", config_reset=True, rewrite=dict(CHECKPOINT))
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_purge.return_value = True

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        mock_repartition.assert_not_awaited()
        assert mock_purge.await_args is not None
        assert mock_purge.await_args.args[2] == TEMP_URI
        schema.abandon_repartition_if_claimed.assert_called_once()
        reasons = [c.args[1].get("reason") for c in mock_capture.call_args_list]
        assert reasons == ["append_never_merges"]

    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_cleared_reset_rewrites_on_the_next_run(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture: MagicMock,
    ) -> None:
        mock_schema_model.SyncType.FULL_REFRESH = "full_refresh"
        schema = _reset_schema(config_reset=True)
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.return_value = {"outcome": "completed"}
        inputs = RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID)

        _maybe_repartition_table(inputs, MagicMock())
        mock_repartition.assert_not_awaited()

        schema.sync_type_config = {}
        _maybe_repartition_table(inputs, MagicMock())

        mock_repartition.assert_awaited_once()
        assert mock_repartition.await_args is not None
        assert mock_repartition.await_args.kwargs["target"].partition_format == PENDING_TARGET["partition_format"]

    @pytest.mark.parametrize(
        "initial_sync_complete, expect_measured",
        [(True, True), (False, False)],
        ids=["complete_table_is_measured", "partly_loaded_table_is_not_measured"],
    )
    @patch(f"{MODULE}._maybe_flag_pre_extraction")
    @patch(f"{MODULE}.needs_pre_extraction_detection", return_value=True)
    @patch(f"{MODULE}.pre_extraction_measurement_is_redundant", return_value=False)
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_pending_reset_only_takes_a_target_from_a_complete_table(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_capture: MagicMock,
        _mock_redundant: MagicMock,
        _mock_needs_detection: MagicMock,
        mock_flag: MagicMock,
        initial_sync_complete: bool,
        expect_measured: bool,
    ) -> None:
        mock_schema_model.SyncType.FULL_REFRESH = "full_refresh"
        schema = _reset_schema(config_reset=True, pending=None, initial_sync_complete=initial_sync_complete)
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_flag.return_value = PENDING_TARGET

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        assert mock_flag.call_count == (1 if expect_measured else 0)
        mock_repartition.assert_not_awaited()

    @pytest.mark.parametrize(
        "purge_result, expect_checkpoint_cleared",
        [(True, True), (False, False), (OSError("delete failed"), False)],
        ids=["deleted", "refused", "failed"],
    )
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.clear_repartition_checkpoint_if_claimed")
    @patch(f"{MODULE}.release_repartition_hold_if_claimed")
    @patch(f"{MODULE}.purge_abandoned_rewrite_temp", new_callable=AsyncMock)
    def test_the_checkpoint_stays_until_its_temp_table_is_deleted(
        self,
        mock_purge: AsyncMock,
        mock_release: MagicMock,
        mock_clear_checkpoint: MagicMock,
        _mock_heartbeater: MagicMock,
        _mock_capture: MagicMock,
        _mock_capture_exception: MagicMock,
        purge_result: bool | Exception,
        expect_checkpoint_cleared: bool,
    ) -> None:
        schema = _reset_schema(config_reset=True, rewrite=dict(CHECKPOINT))
        if isinstance(purge_result, Exception):
            mock_purge.side_effect = purge_result
        else:
            mock_purge.return_value = purge_result

        _defer_to_reset(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            schema,
            MagicMock(),
            "proactive_threshold",
            MagicMock(),
        )

        # A checkpoint that stays must not hold the import that does the reset.
        mock_release.assert_called_once()
        assert mock_clear_checkpoint.call_count == (1 if expect_checkpoint_cleared else 0)


class TestAbandonedTempCleanup:
    @pytest.mark.parametrize(
        "attempts, rewrite_error",
        [
            (0, RepartitionTooLargeForBudgetError("one budget cannot cover the table")),
            (MAX_REPARTITION_ATTEMPTS - 1, ValueError("rewrite failed")),
            (MAX_REPARTITION_ATTEMPTS, None),
            (0, RepartitionPartitionTooLargeError("a partition is over the budget")),
        ],
        ids=[
            "too_large_for_budget",
            "failed_on_the_last_attempt",
            "attempts_spent_before_the_rewrite",
            "over_a_partition_limit",
        ],
    )
    @patch(f"{MODULE}.capture_exception")
    @patch(f"{MODULE}.purge_abandoned_rewrite_temp", new_callable=AsyncMock)
    @patch(f"{MODULE}.capture_repartition_event")
    @patch(f"{MODULE}.HeartbeaterSync")
    @patch(f"{MODULE}.repartition_table_in_place", new_callable=AsyncMock)
    @patch(f"{MODULE}.DeltaTableRef")
    @patch(f"{MODULE}.ExternalDataJob")
    @patch(f"{MODULE}.ExternalDataSchema")
    def test_a_rewrite_that_is_given_up_deletes_its_temp_table(
        self,
        mock_schema_model: MagicMock,
        _mock_job_model: MagicMock,
        _mock_helper_cls: MagicMock,
        mock_repartition: AsyncMock,
        _mock_heartbeater: MagicMock,
        _mock_capture: MagicMock,
        mock_purge: AsyncMock,
        _mock_capture_exception: MagicMock,
        attempts: int,
        rewrite_error: Exception | None,
    ) -> None:
        mock_schema_model.SyncType.FULL_REFRESH = "full_refresh"
        schema = _reset_schema(pending={**PENDING_TARGET, "attempts": attempts}, rewrite=dict(CHECKPOINT))
        mock_schema_model.objects.select_related.return_value.get.return_value = schema
        mock_repartition.side_effect = rewrite_error
        mock_purge.return_value = True

        _maybe_repartition_table(
            RepartitionActivityInputs(team_id=TEAM_ID, schema_id=SCHEMA_ID, job_id=JOB_ID, source_id=SOURCE_ID),
            MagicMock(),
        )

        mock_purge.assert_awaited_once()
        assert mock_purge.await_args is not None
        assert mock_purge.await_args.args[2] == TEMP_URI
