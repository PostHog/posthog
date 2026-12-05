import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.api.test.test_organization import create_organization
from posthog.api.test.test_team import create_team

from products.warehouse_sources.backend.facade.contracts import MAX_PARTITIONING_KEYS, RepartitionRequest
from products.warehouse_sources.backend.logic.partitioning import (
    RepartitionTrigger,
    StagedRepartition,
    SyncJobTiming,
    build_repartition_target,
    cached_live_partition_bytes,
    estimate_largest_partition_bytes,
    stage_repartition,
    sync_stats_windows,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    MANUAL_RUN_REQUESTED_AT_KEY,
    ExternalDataSchema,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.repartition_history import (
    ExternalDataSchemaRepartition,
    RepartitionStatus,
)

_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_LOGIC = "products.warehouse_sources.backend.logic.partitioning"


def _schema(**config: Any) -> ExternalDataSchema:
    return ExternalDataSchema(name="t", sync_type_config=config)


def _target(mode: str, keys: list[str], **scheme: Any) -> dict[str, Any]:
    return {
        "partition_mode": mode,
        "partition_format": None,
        "partition_count": None,
        "partition_size": None,
        "partition_keys": keys,
        **scheme,
    }


class TestEstimateLargestPartitionBytes(SimpleTestCase):
    @parameterized.expand(
        [
            # A coarser datetime tier merges whole partitions, so the simulation is exact.
            (
                "datetime_day_to_month_sums_the_month",
                {"partition_mode": "datetime", "partition_format": "day", "partitioning_keys": ["at"]},
                {"2026-01-01": 100, "2026-01-02": 200, "2026-02-01": 50},
                _target("datetime", ["at"], partition_format="month"),
                300,
            ),
            # A finer tier of the same key can only split partitions.
            (
                "datetime_finer_never_grows",
                {"partition_mode": "datetime", "partition_format": "month", "partitioning_keys": ["at"]},
                {"2026-01": 400, "2026-02": 100},
                _target("datetime", ["at"], partition_format="day"),
                400,
            ),
            # An ISO week can take rows from the end of one month and the start of the next.
            (
                "datetime_month_to_week_can_join_two_months",
                {"partition_mode": "datetime", "partition_format": "month", "partitioning_keys": ["at"]},
                {"2026-01": 400, "2026-02": 100},
                _target("datetime", ["at"], partition_format="week"),
                800,
            ),
            # A divisor of the md5 count merges whole buckets.
            (
                "md5_divisor_is_exact",
                {"partition_mode": "md5", "partition_count": 4, "partitioning_keys": ["k"]},
                {"0": 10, "1": 20, "2": 30, "3": 40},
                _target("md5", ["k"], partition_count=2),
                60,
            ),
            # A count that is not a divisor reshuffles rows; the current skew carries over.
            (
                "md5_non_divisor_keeps_the_skew",
                {"partition_mode": "md5", "partition_count": 4, "partitioning_keys": ["k"]},
                {"0": 10, "1": 10, "2": 10, "3": 70},
                _target("md5", ["k"], partition_count=3),
                94,
            ),
            # Hashing the primary key spreads rows evenly, whatever the current scheme is.
            (
                "md5_on_primary_key_from_another_mode",
                {"partition_mode": "datetime", "partition_format": "day", "primary_key_columns": ["id"]},
                {"2026-01-01": 900, "2026-01-02": 100},
                _target("md5", ["id"], partition_count=4),
                250,
            ),
            (
                "numerical_multiple_is_exact",
                {"partition_mode": "numerical", "partition_size": 10, "partitioning_keys": ["n"]},
                {"0": 5, "1": 6, "2": 7, "3": 8},
                _target("numerical", ["n"], partition_size=20),
                15,
            ),
            (
                "numerical_finer_divisor_never_grows",
                {"partition_mode": "numerical", "partition_size": 10, "partitioning_keys": ["n"]},
                {"0": 5, "1": 9},
                _target("numerical", ["n"], partition_size=5),
                9,
            ),
            (
                "numerical_finer_non_divisor_can_straddle",
                {"partition_mode": "numerical", "partition_size": 10, "partitioning_keys": ["n"]},
                {"0": 5, "1": 9},
                _target("numerical", ["n"], partition_size=3),
                18,
            ),
            # Partition sizes under a new key or mode are not in the Delta log.
            (
                "mode_change_is_unknown",
                {"partition_mode": "md5", "partition_count": 4, "partitioning_keys": ["k"]},
                {"0": 10},
                _target("datetime", ["at"], partition_format="day"),
                None,
            ),
            (
                "numerical_non_multiple_coarsening_is_unknown",
                {"partition_mode": "numerical", "partition_size": 10, "partitioning_keys": ["n"]},
                {"0": 5, "1": 6},
                _target("numerical", ["n"], partition_size=25),
                None,
            ),
            (
                "empty_table_fits",
                {"partition_mode": "md5", "partition_count": 4},
                {},
                _target("md5", [], partition_count=1),
                0,
            ),
        ]
    )
    def test_estimate(
        self,
        _name: str,
        config: dict[str, Any],
        partition_bytes: dict[str | None, int],
        target: dict[str, Any],
        expected: int | None,
    ) -> None:
        assert estimate_largest_partition_bytes(_schema(**config), partition_bytes, target) == expected


def _request(keys: list[str], **scheme: Any) -> RepartitionRequest:
    return RepartitionRequest(
        partition_mode=scheme.get("partition_mode", "md5"),
        partitioning_keys=tuple(keys),
        partition_format=scheme.get("partition_format"),
        partition_count=scheme.get("partition_count", 8),
        partition_size=scheme.get("partition_size"),
    )


class TestBuildRepartitionTargetKeys(SimpleTestCase):
    @parameterized.expand(
        [
            (f"{name}_{trigger}", keys, trigger, refusal)
            for trigger in ("user", "admin")
            for name, keys, refusal in [
                ("distinct_keys", ["id", "created_at"], None),
                ("duplicate_same_case", ["id", "id"], "Remove the repeated keys: id."),
                ("duplicate_other_case", ["id", "ID"], "Remove the repeated keys: ID."),
                ("at_the_key_cap", [f"c{i}" for i in range(MAX_PARTITIONING_KEYS)], None),
                (
                    "one_over_the_key_cap",
                    [f"c{i}" for i in range(MAX_PARTITIONING_KEYS + 1)],
                    f"Choose at most {MAX_PARTITIONING_KEYS} partitioning keys.",
                ),
                (
                    "many_copies_of_one_key",
                    ["id"] * 100_000,
                    f"Choose at most {MAX_PARTITIONING_KEYS} partitioning keys.",
                ),
            ]
        ]
    )
    def test_keys(self, _name: str, keys: list[str], trigger: RepartitionTrigger, refusal: str | None) -> None:
        schema = _schema(partition_mode="md5", partition_count=4, partitioning_keys=["id"], primary_key_columns=["id"])

        staged = build_repartition_target(schema, _request(keys), trigger_reason=trigger)

        if refusal is None:
            assert isinstance(staged, StagedRepartition)
            assert staged.target["partition_keys"] == keys
        else:
            assert isinstance(staged, str)
            assert staged.endswith(refusal)


class TestCachedLivePartitionBytes(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        source = ExternalDataSource.objects.create(
            team=self.team, source_id=str(uuid.uuid4()), connection_id=str(uuid.uuid4()), source_type="Postgres"
        )
        self.schema = ExternalDataSchema.objects.create(name="orders", team=self.team, source=source)

    def _complete_a_job(self) -> None:
        ExternalDataJob.objects.create(
            team=self.team,
            pipeline=self.schema.source,
            schema=self.schema,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=1,
        )

    def _start_a_job(self) -> None:
        ExternalDataJob.objects.create(
            team=self.team,
            pipeline=self.schema.source,
            schema=self.schema,
            status=ExternalDataJob.Status.RUNNING,
            rows_synced=0,
        )

    def _repartition(self) -> None:
        self.schema.sync_type_config = {"last_repartition_at": "2026-06-01T11:00:00+00:00"}
        self.schema.save(update_fields=["sync_type_config"])

    @parameterized.expand(
        [
            ("nothing_changed", None, 1),
            ("a_running_job_is_not_new_data", "_start_a_job", 1),
            ("a_completed_job", "_complete_a_job", 2),
            ("a_completed_repartition", "_repartition", 2),
        ]
    )
    def test_reads_again_only_after_new_data(self, _name: str, change: str | None, expected_reads: int) -> None:
        self._complete_a_job()
        with patch(f"{_LOGIC}.measure_live_partition_bytes", side_effect=[{"0": 100}, {"0": 200}]) as measure:
            first = cached_live_partition_bytes(self.schema)
            if change is not None:
                getattr(self, change)()
            second = cached_live_partition_bytes(self.schema)

        assert measure.call_count == expected_reads
        assert first == {"0": 100}
        assert second == ({"0": 100} if expected_reads == 1 else {"0": 200})

    def test_a_table_with_no_delta_log_yet_is_cached(self) -> None:
        with patch(f"{_LOGIC}.measure_live_partition_bytes", return_value=None) as measure:
            assert cached_live_partition_bytes(self.schema) is None
            assert cached_live_partition_bytes(self.schema) is None

        assert measure.call_count == 1

    def test_a_failed_read_is_not_cached(self) -> None:
        with patch(f"{_LOGIC}.measure_live_partition_bytes", side_effect=[OSError("bucket"), {"0": 100}]) as measure:
            with self.assertRaises(OSError):
                cached_live_partition_bytes(self.schema)
            assert cached_live_partition_bytes(self.schema) == {"0": 100}

        assert measure.call_count == 2

    def test_another_schema_does_not_share_the_cache(self) -> None:
        other = ExternalDataSchema.objects.create(name="users", team=self.team, source=self.schema.source)
        with patch(f"{_LOGIC}.measure_live_partition_bytes", side_effect=[{"0": 100}, {"0": 200}]):
            assert cached_live_partition_bytes(self.schema) == {"0": 100}
            assert cached_live_partition_bytes(other) == {"0": 200}


def _completed(finished_at: datetime) -> ExternalDataSchemaRepartition:
    return ExternalDataSchemaRepartition(status=RepartitionStatus.COMPLETED, finished_at=finished_at)


def _job(created_at: datetime, seconds: float, rows: int | None = 100) -> SyncJobTiming:
    return SyncJobTiming(job_id=str(created_at), created_at=created_at, duration_seconds=seconds, rows_synced=rows)


class TestSyncStatsWindows(SimpleTestCase):
    def test_windows_split_at_each_completed_repartition(self) -> None:
        first = _completed(_T0 + timedelta(days=2))
        failed = ExternalDataSchemaRepartition(status=RepartitionStatus.FAILED, finished_at=_T0 + timedelta(days=3))
        second = _completed(_T0 + timedelta(days=4))
        jobs = [
            _job(_T0, 10),
            _job(_T0 + timedelta(days=1), 30),
            _job(_T0 + timedelta(days=2, hours=1), 100, rows=1000),
            _job(_T0 + timedelta(days=5), 5),
        ]

        windows = sync_stats_windows([second, failed, first], jobs)

        assert [(w.start, w.end, w.job_count) for w in windows] == [
            (None, first.finished_at, 2),
            (first.finished_at, second.finished_at, 1),
            (second.finished_at, None, 1),
        ]
        assert windows[0].median_duration_seconds == 20
        assert windows[0].p90_duration_seconds == 30
        assert windows[1].median_rows_per_second == 10
        assert windows[1].repartition_id == str(first.id)

    def test_no_repartition_gives_one_window_and_empty_stats_are_null(self) -> None:
        windows = sync_stats_windows([], [_job(_T0, 0, rows=0)])

        assert len(windows) == 1
        assert windows[0].job_count == 1
        assert windows[0].median_rows_per_second is None
        assert sync_stats_windows([], [])[0].median_duration_seconds is None


_PARTITIONING_LOGIC = "products.warehouse_sources.backend.logic.partitioning"


@pytest.mark.django_db
@pytest.mark.parametrize("trigger_reason", ["user", "admin"])
def test_a_staged_repartition_requests_a_manual_run_before_the_workflow_starts(trigger_reason: str) -> None:
    team = create_team(organization=create_organization("test org"))
    source = ExternalDataSource.objects.create(team=team, source_type="Postgres", job_inputs={})
    schema = ExternalDataSchema.objects.create(
        name="orders",
        team=team,
        source=source,
        sync_type_config={
            "partitioning_enabled": True,
            "partition_mode": "md5",
            "partition_count": 4,
            "partitioning_keys": ["id"],
            "primary_key_columns": ["id"],
            "failure_streak": {"runs": 8, "last_failed_at": datetime.now(UTC).isoformat()},
        },
    )
    marker_present_at_start: list[bool] = []

    def start_workflow(*args: Any, **kwargs: Any) -> None:
        stored = ExternalDataSchema.objects.get(id=schema.id).sync_type_config
        marker_present_at_start.append(
            MANUAL_RUN_REQUESTED_AT_KEY in stored and stored["failure_streak"].get("manual_run_requested") is True
        )

    with (
        patch(f"{_PARTITIONING_LOGIC}.cached_live_partition_bytes", return_value={"0": 100, "1": 100}),
        patch(f"{_PARTITIONING_LOGIC}.sync_connect"),
        patch(f"{_PARTITIONING_LOGIC}.is_schedule_paused", return_value=True),
        patch(f"{_PARTITIONING_LOGIC}.start_external_data_workflow", side_effect=start_workflow),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller.posthoganalytics"
        ),
    ):
        outcome = stage_repartition(
            schema,
            RepartitionRequest(
                partition_mode="md5",
                partitioning_keys=("id",),
                partition_format=None,
                partition_count=8,
                partition_size=None,
            ),
            trigger_reason=trigger_reason,  # type: ignore[arg-type]
        )

    assert outcome.run_started is True, outcome.message
    assert marker_present_at_start == [True]
    schema.refresh_from_db()
    assert schema.repartition_pending is not None
    assert schema.sync_type_config[MANUAL_RUN_REQUESTED_AT_KEY]
