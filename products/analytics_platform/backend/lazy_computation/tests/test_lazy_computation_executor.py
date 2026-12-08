import time as time_mod
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event
from unittest.mock import patch

from django.db import IntegrityError
from django.test import SimpleTestCase, override_settings
from django.utils import timezone as django_timezone

from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from temporalio.exceptions import CancelledError

from posthog.schema import BaseMathType, DateRange, EventsNode, HogQLQueryModifiers, TrendsQuery

from posthog.hogql import ast
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.preaggregation.sql import DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE
from posthog.models.event.new_events_schema import events_read_settings, new_events_schema_for_request
from posthog.models.instance_setting import override_instance_config
from posthog.settings import CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA, HOGQL_INCREASED_MAX_EXECUTION_TIME

from products.analytics_platform.backend.lazy_computation.computation_notifications import (
    job_channel,
    set_ch_query_started,
)
from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_RETRIES,
    DEFAULT_TTL_SCHEDULE,
    DEFAULT_WAIT_TIMEOUT_SECONDS,
    EXPIRY_BUFFER_SECONDS,
    NON_RETRYABLE_CLICKHOUSE_ERROR_CODES,
    PREAGGREGATION_INSERT_QUORUM,
    PREAGGREGATION_INSERT_QUORUM_TIMEOUT_MS,
    BuildRange,
    LazyComputationExecutor,
    LazyComputationQuery,
    LazyComputationResult,
    LazyComputationTable,
    ServedWindow,
    TtlSchedule,
    _build_manual_insert_sql,
    _get_insert_settings,
    _written_rows,
    build_lazy_computation_insert_sql,
    clamp_ranges_to_data_horizon,
    compute_query_hash,
    create_lazy_computation_job,
    ensure_precomputed,
    filter_overlapping_jobs,
    find_existing_jobs,
    find_missing_contiguous_windows,
    is_non_retryable_error,
    parse_ttl_schedule,
    run_lazy_computation_insert,
    split_ranges_by_ttl,
)
from products.analytics_platform.backend.models import PreaggregationJob
from products.product_analytics.backend.facade.queries import TrendsQueryRunner


class TestComputationJob(BaseTest):
    def test_create_and_read_job_by_hash(self):
        query_hash = "abc123def456"

        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )

        retrieved = PreaggregationJob.objects.filter(
            team=self.team,
            query_hash=query_hash,
        ).first()

        assert retrieved is not None
        assert retrieved.id == job.id
        assert retrieved.query_hash == query_hash

    @parameterized.expand(
        [
            ("pending_blocks", PreaggregationJob.Status.PENDING, False),
            ("ready_does_not_block", PreaggregationJob.Status.READY, True),
        ]
    )
    def test_create_job_conflicts_only_with_pending_rows(self, _name, seeded_status, expect_created):
        query_hash = "abc123def456"
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 2, tzinfo=UTC)
        PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=start,
            time_range_end=end,
            status=seeded_status,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        job = create_lazy_computation_job(self.team, query_hash, start, end)

        row_count = PreaggregationJob.objects.filter(team=self.team, query_hash=query_hash).count()
        if expect_created:
            assert job is not None
            assert row_count == 2
        else:
            assert job is None
            assert row_count == 1


class TestComputeQueryHash(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "different_event_filter",
                ("SELECT uniqExact(person_id) FROM events WHERE event = '$pageview'", None),
                ("SELECT uniqExact(person_id) FROM events WHERE event = '$pageleave'", None),
            ),
            (
                "different_aggregation",
                ("SELECT uniqExact(person_id) FROM events WHERE event = '$pageview'", None),
                ("SELECT count() FROM events WHERE event = '$pageview'", None),
            ),
            (
                "different_timezone",
                ("SELECT uniqExact(person_id) FROM events", "UTC"),
                ("SELECT uniqExact(person_id) FROM events", "America/New_York"),
            ),
        ]
    )
    def test_similar_queries_hash_differently(self, name, qt1, qt2):
        (q1, t1) = qt1
        (q2, t2) = qt2
        s1 = parse_select(q1)
        s2 = parse_select(q2)
        assert isinstance(s1, ast.SelectQuery)
        assert isinstance(s2, ast.SelectQuery)
        query_info1 = LazyComputationQuery(query=s1, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone=t1)
        query_info2 = LazyComputationQuery(query=s2, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone=t2)

        hash1 = compute_query_hash(query_info1)
        hash2 = compute_query_hash(query_info2)

        assert hash1 != hash2, f"Expected different hashes for {name}"


class TestFindMissingContiguousWindows(BaseTest):
    def test_returns_single_contiguous_range_if_no_jobs_exist(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 4, tzinfo=UTC)

        existing_jobs: list[PreaggregationJob] = []

        missing = find_missing_contiguous_windows(existing_jobs, start, end)

        # Should merge Jan 1, 2, 3 into a single contiguous range
        assert len(missing) == 1
        assert missing[0] == (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC))

    def test_returns_two_ranges_when_middle_job_exists(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 4, tzinfo=UTC)

        # Create a job for Jan 2
        jan2_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 2, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )

        missing = find_missing_contiguous_windows([jan2_job], start, end)

        # Should return two separate ranges: Jan 1 and Jan 3
        assert len(missing) == 2
        assert missing[0] == (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 2, tzinfo=UTC))
        assert missing[1] == (datetime(2024, 1, 3, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC))

    def test_returns_multiple_ranges_with_gaps(self):
        """Test that multiple non-contiguous gaps result in multiple ranges."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 10, tzinfo=UTC)

        # Create jobs for Jan 3-4 and Jan 7
        jan3_4_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 3, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 5, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        jan7_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 7, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 8, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )

        missing = find_missing_contiguous_windows([jan3_4_job, jan7_job], start, end)

        # Missing: Jan 1-2, Jan 5-6, Jan 8-9 -> 3 contiguous ranges
        assert len(missing) == 3
        assert missing[0] == (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC))
        assert missing[1] == (datetime(2024, 1, 5, tzinfo=UTC), datetime(2024, 1, 7, tzinfo=UTC))
        assert missing[2] == (datetime(2024, 1, 8, tzinfo=UTC), datetime(2024, 1, 10, tzinfo=UTC))

    def test_treats_pending_job_as_covered(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 4, tzinfo=UTC)

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 2, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
        )

        missing = find_missing_contiguous_windows([pending_job], start, end)

        # PENDING job should be treated as covered (someone is already working on it)
        assert len(missing) == 2
        assert missing[0] == (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 2, tzinfo=UTC))
        assert missing[1] == (datetime(2024, 1, 3, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC))

    @parameterized.expand(
        [
            ("same_end_covered", datetime(2024, 1, 3, 12, tzinfo=UTC), []),
            (
                "later_end_rebuilds_final_day",
                datetime(2024, 1, 4, tzinfo=UTC),
                [(datetime(2024, 1, 3, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC))],
            ),
        ]
    )
    def test_final_window_only_requires_coverage_up_to_requested_end(self, _name, end, expected_missing):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        full_days_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        tail_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 3, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, 12, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )

        missing = find_missing_contiguous_windows([full_days_job, tail_job], start, end)

        assert missing == expected_missing


class TestClampRangesToDataHorizon(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "no_horizon_wraps_unchanged",
                [(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC), 60)],
                None,
                [
                    BuildRange(
                        start=datetime(2024, 1, 1, tzinfo=UTC), end=datetime(2024, 1, 4, tzinfo=UTC), ttl_seconds=60
                    )
                ],
            ),
            (
                "crossing_multi_day_range_splits_at_day_boundary",
                [(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC), 60)],
                datetime(2024, 1, 3, 12, tzinfo=UTC),
                [
                    BuildRange(
                        start=datetime(2024, 1, 1, tzinfo=UTC), end=datetime(2024, 1, 3, tzinfo=UTC), ttl_seconds=60
                    ),
                    BuildRange(
                        start=datetime(2024, 1, 3, tzinfo=UTC), end=datetime(2024, 1, 3, 12, tzinfo=UTC), ttl_seconds=60
                    ),
                ],
            ),
            (
                "crossing_single_day_range_clamps_without_split",
                [(datetime(2024, 1, 3, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC), 60)],
                datetime(2024, 1, 3, 12, tzinfo=UTC),
                [
                    BuildRange(
                        start=datetime(2024, 1, 3, tzinfo=UTC), end=datetime(2024, 1, 3, 12, tzinfo=UTC), ttl_seconds=60
                    )
                ],
            ),
            (
                "midnight_horizon_is_noop",
                [(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC), 60)],
                datetime(2024, 1, 3, tzinfo=UTC),
                [
                    BuildRange(
                        start=datetime(2024, 1, 1, tzinfo=UTC), end=datetime(2024, 1, 3, tzinfo=UTC), ttl_seconds=60
                    )
                ],
            ),
        ]
    )
    def test_clamps_and_splits(self, _name, ttl_ranges, horizon, expected):
        assert clamp_ranges_to_data_horizon(ttl_ranges, horizon) == expected


class TestFilterOverlappingJobs(BaseTest):
    def test_empty_list(self):
        result = filter_overlapping_jobs([])
        assert result == []

    def test_single_job(self):
        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        result = filter_overlapping_jobs([job])
        assert len(result) == 1
        assert result[0].id == job.id

    def test_non_overlapping_jobs(self):
        job1 = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        job2 = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 3, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 4, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        result = filter_overlapping_jobs([job1, job2])
        assert len(result) == 2

    def test_overlapping_jobs_keeps_newer(self):
        """When two jobs overlap, the more recently created one should be kept."""
        older_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        newer_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 2, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 4, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        result = filter_overlapping_jobs([older_job, newer_job])
        assert len(result) == 1
        assert result[0].id == newer_job.id

    def test_adjacent_jobs_not_overlapping(self):
        """Jobs that touch at boundaries [1,2) and [2,3) should not be considered overlapping."""
        job1 = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        job2 = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 2, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        result = filter_overlapping_jobs([job1, job2])
        assert len(result) == 2

    def test_multiple_overlapping_keeps_newest(self):
        """With multiple overlapping jobs, only the newest should be kept."""
        job1 = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 5, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        job2 = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 2, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 4, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        job3 = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 3, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 6, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        result = filter_overlapping_jobs([job1, job2, job3])
        # job3 is newest, so it's selected first. Then job1 and job2 both overlap with job3.
        assert len(result) == 1
        assert result[0].id == job3.id

    def test_mixed_overlapping_and_non_overlapping(self):
        """Some jobs overlap, others don't - keep non-overlapping ones plus newest of overlapping."""
        # Non-overlapping job at the start
        job_early = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        # Two overlapping jobs in the middle
        job_mid_old = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 5, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 8, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        job_mid_new = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 6, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 9, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )
        # Non-overlapping job at the end
        job_late = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 15, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 16, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
        )

        result = filter_overlapping_jobs([job_early, job_mid_old, job_mid_new, job_late])

        # Should have: job_late (newest), job_mid_new (newest of overlap), job_early (no overlap)
        assert len(result) == 3
        result_ids = {j.id for j in result}
        assert job_early.id in result_ids
        assert job_mid_new.id in result_ids
        assert job_late.id in result_ids
        assert job_mid_old.id not in result_ids


class TestBuildComputationInsertSQL(BaseTest):
    def _make_select_query(self, where_clause: str = "") -> ast.SelectQuery:
        """Create a valid computation select query with 3 expressions."""
        where = f"WHERE {where_clause}" if where_clause else ""
        s = parse_select(f"SELECT 1 as col1, 2 as col2, 3 as col3 FROM events {where}")
        assert isinstance(s, ast.SelectQuery)
        return s

    def test_query_without_where(self):
        job_id = "11111111-1111-1111-1111-111111111111"
        select_query = self._make_select_query()
        expires_at = datetime(2024, 1, 8, tzinfo=UTC)

        sql, values = build_lazy_computation_insert_sql(
            team=self.team,
            job_id=job_id,
            select_query=select_query,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            expires_at=expires_at,
        )

        # Check that SQL structure is correct
        assert "INSERT INTO preaggregation_results" in sql
        assert "team_id" in sql
        assert "job_id" in sql
        assert "expires_at" in sql

    def test_query_with_existing_where(self):
        job_id = "11111111-1111-1111-1111-111111111111"
        select_query = self._make_select_query("event = 'test'")
        expires_at = datetime(2024, 1, 8, tzinfo=UTC)

        sql, values = build_lazy_computation_insert_sql(
            team=self.team,
            job_id=job_id,
            select_query=select_query,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            expires_at=expires_at,
        )

        # Check that SQL structure is correct and includes event filter
        assert "INSERT INTO preaggregation_results" in sql
        assert "expires_at" in sql

    @parameterized.expand(
        [
            ("job_id_1", "11111111-1111-1111-1111-111111111111"),
            ("job_id_2", "22222222-2222-2222-2222-222222222222"),
        ]
    )
    def test_different_job_ids(self, name, job_id):
        select_query = self._make_select_query()
        expires_at = datetime(2024, 1, 8, tzinfo=UTC)

        sql, values = build_lazy_computation_insert_sql(
            team=self.team,
            job_id=job_id,
            select_query=select_query,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            expires_at=expires_at,
        )

        # Check that SQL structure is correct and job_id is in the parameterized values
        assert "job_id" in sql
        assert job_id in values.values()

    def test_does_not_mutate_original_query(self):
        job_id = "11111111-1111-1111-1111-111111111111"
        select_query = self._make_select_query()
        original_where = select_query.where
        original_select_len = len(select_query.select)
        expires_at = datetime(2024, 1, 8, tzinfo=UTC)

        build_lazy_computation_insert_sql(
            team=self.team,
            job_id=job_id,
            select_query=select_query,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            expires_at=expires_at,
        )

        assert select_query.where == original_where
        assert len(select_query.select) == original_select_len


class TestExecuteComputationJobs(ClickhouseTestMixin, BaseTest):
    def _make_computation_query(self) -> ast.SelectQuery:
        """Create a query that produces columns matching the computation table schema."""
        s = parse_select(
            """
            SELECT
                toStartOfDay(timestamp) as time_window_start,
                [] as breakdown_value,
                uniqExactState(person_id) as uniq_exact_state
            FROM events
            WHERE event = '$pageview'
            GROUP BY time_window_start
            """
        )
        assert isinstance(s, ast.SelectQuery)
        return s

    def _create_pageview_events(self):
        """Create pageview events across Jan 2024."""
        _create_event(
            team=self.team, event="$pageview", distinct_id="user1", timestamp=datetime(2024, 1, 1, 12, tzinfo=UTC)
        )
        _create_event(
            team=self.team, event="$pageview", distinct_id="user2", timestamp=datetime(2024, 1, 2, 12, tzinfo=UTC)
        )
        _create_event(
            team=self.team, event="$pageview", distinct_id="user3", timestamp=datetime(2024, 1, 3, 12, tzinfo=UTC)
        )

    def _query_computation_results(self, job_ids: list) -> list:
        """Query the computation results table for specific job IDs."""
        job_id_strs = [str(job_id) for job_id in job_ids]
        result = sync_execute(
            f"""
            SELECT
                team_id,
                job_id,
                time_window_start,
                breakdown_value,
                uniqExactMerge(uniq_exact_state) as unique_users
            FROM {DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE()}
            WHERE team_id = %(team_id)s AND job_id IN %(job_ids)s
            GROUP BY team_id, job_id, time_window_start, breakdown_value
            ORDER BY time_window_start
            """,
            {"team_id": self.team.id, "job_ids": job_id_strs},
        )
        return result

    def test_creates_single_job_for_contiguous_date_range(self):
        self._create_pageview_events()

        query = self._make_computation_query()
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )

        result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 4, tzinfo=UTC),
        )

        assert isinstance(result, LazyComputationResult)
        assert result.ready is True
        assert len(result.errors) == 0
        assert len(result.job_ids) == 1

        # Verify job exists in PostgreSQL with correct range
        job = PreaggregationJob.objects.get(id=result.job_ids[0])
        assert job.status == PreaggregationJob.Status.READY
        assert job.time_range_start == datetime(2024, 1, 1, tzinfo=UTC)
        assert job.time_range_end == datetime(2024, 1, 4, tzinfo=UTC)

        # Verify actual data in ClickHouse
        ch_results = self._query_computation_results(result.job_ids)
        assert len(ch_results) == 3  # 3 days with events
        # Each day has 1 unique user
        assert ch_results[0][4] == 1  # Jan 1: user1
        assert ch_results[1][4] == 1  # Jan 2: user2
        assert ch_results[2][4] == 1  # Jan 3: user3

    def test_reuses_existing_job(self):
        self._create_pageview_events()

        query = self._make_computation_query()
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )

        # First: run for Jan 1-2
        first_result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
        )

        assert first_result.ready is True
        assert len(first_result.job_ids) == 1
        first_job_id = first_result.job_ids[0]

        # Verify data was inserted
        ch_results_1 = self._query_computation_results([first_job_id])
        assert len(ch_results_1) == 1  # Jan 1

        # Second: run again for same range
        second_result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
        )

        # Should reuse the existing job
        assert second_result.ready is True
        assert len(second_result.job_ids) == 1
        assert second_result.job_ids[0] == first_job_id

        # Verify only 1 job exists in PostgreSQL
        job = PreaggregationJob.objects.get(id=first_job_id)
        total_jobs = PreaggregationJob.objects.filter(
            team=self.team,
            query_hash=job.query_hash,
            status=PreaggregationJob.Status.READY,
        ).count()
        assert total_jobs == 1

    def test_creates_two_contiguous_ranges_when_middle_exists(self):
        """Test that contiguous missing ranges are created when some jobs already exist."""
        self._create_pageview_events()

        query = self._make_computation_query()
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )

        # First: Create job for Jan 2 only
        jan2_result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 2, tzinfo=UTC),
            end=datetime(2024, 1, 3, tzinfo=UTC),
        )
        assert jan2_result.ready is True
        assert len(jan2_result.job_ids) == 1
        jan2_job_id = jan2_result.job_ids[0]

        # Verify Jan 2 data
        ch_results_jan2 = self._query_computation_results([jan2_job_id])
        assert len(ch_results_jan2) == 1
        assert ch_results_jan2[0][4] == 1  # user2

        # Second: Run for Jan 1-4 (Jan 2 is covered)
        # Missing: Jan 1, Jan 3 -> 2 contiguous ranges
        result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 4, tzinfo=UTC),
        )

        assert result.ready is True
        # 3 jobs: existing Jan 2 + 2 new ranges (Jan 1, Jan 3)
        assert len(result.job_ids) == 3
        assert jan2_job_id in result.job_ids

        # Verify jobs in PostgreSQL
        postgres_jobs = list(
            PreaggregationJob.objects.filter(
                team=self.team,
                id__in=result.job_ids,
                status=PreaggregationJob.Status.READY,
            ).order_by("time_range_start")
        )
        assert len(postgres_jobs) == 3
        assert postgres_jobs[0].time_range_start == datetime(2024, 1, 1, tzinfo=UTC)
        assert postgres_jobs[0].time_range_end == datetime(2024, 1, 2, tzinfo=UTC)
        assert postgres_jobs[1].time_range_start == datetime(2024, 1, 2, tzinfo=UTC)
        assert postgres_jobs[1].time_range_end == datetime(2024, 1, 3, tzinfo=UTC)
        assert postgres_jobs[2].time_range_start == datetime(2024, 1, 3, tzinfo=UTC)
        assert postgres_jobs[2].time_range_end == datetime(2024, 1, 4, tzinfo=UTC)

        # Verify all data in ClickHouse
        ch_results = self._query_computation_results(result.job_ids)
        assert len(ch_results) == 3  # 3 days total
        assert ch_results[0][4] == 1  # Jan 1: user1
        assert ch_results[1][4] == 1  # Jan 2: user2
        assert ch_results[2][4] == 1  # Jan 3: user3

    def test_historical_mid_day_end_claims_only_stored_hours_then_heals(self):
        self._create_pageview_events()
        query_info = LazyComputationQuery(
            query=self._make_computation_query(), table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )
        mid_day_end = datetime(2024, 1, 3, 12, tzinfo=UTC)

        first = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=mid_day_end,
            end_is_data_horizon=True,
        )

        assert first.ready is True
        first_claims = sorted(
            (j.time_range_start, j.time_range_end) for j in PreaggregationJob.objects.filter(id__in=first.job_ids)
        )
        assert first_claims == [
            (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC)),
            (datetime(2024, 1, 3, tzinfo=UTC), mid_day_end),
        ]

        second = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=mid_day_end,
            end_is_data_horizon=True,
        )

        assert second.ready is True
        assert set(second.job_ids) == set(first.job_ids)

        third = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 4, tzinfo=UTC),
            end_is_data_horizon=True,
        )

        assert third.ready is True
        third_claims = sorted(
            (j.time_range_start, j.time_range_end) for j in PreaggregationJob.objects.filter(id__in=third.job_ids)
        )
        assert third_claims == [
            (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC)),
            (datetime(2024, 1, 3, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC)),
        ]
        ch_results = self._query_computation_results(third.job_ids)
        assert len(ch_results) == 3

    def test_current_day_end_keeps_full_day_claim(self):
        query_info = LazyComputationQuery(
            query=self._make_computation_query(), table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )

        with time_machine.travel(datetime(2024, 1, 3, 12, tzinfo=UTC), tick=False):
            result = LazyComputationExecutor().execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 3, 12, tzinfo=UTC),
                end_is_data_horizon=True,
            )

        assert result.ready is True
        assert len(result.job_ids) == 1
        job = PreaggregationJob.objects.get(id=result.job_ids[0])
        assert job.time_range_end == datetime(2024, 1, 4, tzinfo=UTC)

    def test_historical_mid_day_end_without_horizon_flag_keeps_full_day_claim(self):
        query_info = LazyComputationQuery(
            query=self._make_computation_query(), table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )

        first = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 3, 12, tzinfo=UTC),
        )
        second = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 3, 12, 30, tzinfo=UTC),
        )

        assert first.ready is True
        assert second.ready is True
        # Whole-day inserts stay valid for any end inside the day, so a varied
        # user-supplied end must reuse the full-day job instead of creating a
        # new partial-tail job per distinct end.
        assert len(first.job_ids) == 1
        assert second.job_ids == first.job_ids
        job = PreaggregationJob.objects.get(id=first.job_ids[0])
        assert job.time_range_end == datetime(2024, 1, 4, tzinfo=UTC)

    def test_takes_over_expired_pending_job(self):
        self._create_pageview_events()

        query = self._make_computation_query()
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )

        # A PENDING row whose executor died: past expires_at, so it is invisible
        # to find_existing_jobs but still holds the unique-index slot.
        blocker = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=compute_query_hash(query_info),
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 4, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() - timedelta(hours=1),
        )

        result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 4, tzinfo=UTC),
        )

        assert result.ready is True
        assert len(result.job_ids) == 1
        assert result.job_ids[0] != blocker.id

        blocker.refresh_from_db()
        assert blocker.status == PreaggregationJob.Status.FAILED
        assert blocker.error == "Expired while pending (owning executor never finished)"

        ch_results = self._query_computation_results(result.job_ids)
        assert len(ch_results) == 3

    def test_does_not_fail_live_pending_job(self):
        query = self._make_computation_query()
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )

        # A healthy in-flight build: PENDING with a future expires_at.
        live_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=compute_query_hash(query_info),
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 4, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        result = LazyComputationExecutor(wait_timeout_seconds=0.3).execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 4, tzinfo=UTC),
        )

        assert result.ready is False
        live_job.refresh_from_db()
        assert live_job.status == PreaggregationJob.Status.PENDING


class TestHogQLQueryWithPrecomputation(ClickhouseTestMixin, BaseTest):
    """Test execute_hogql_query with usePreaggregatedIntermediateResults modifier (lazy computation)."""

    def _create_pageview_events(self):
        """Create pageview events for Jan 1-2, 2025."""
        _create_event(
            team=self.team, event="$pageview", distinct_id="user1", timestamp=datetime(2025, 1, 1, 10, tzinfo=UTC)
        )
        _create_event(
            team=self.team, event="$pageview", distinct_id="user2", timestamp=datetime(2025, 1, 1, 14, tzinfo=UTC)
        )
        _create_event(
            team=self.team, event="$pageview", distinct_id="user3", timestamp=datetime(2025, 1, 2, 9, tzinfo=UTC)
        )
        _create_event(
            team=self.team, event="$pageview", distinct_id="user1", timestamp=datetime(2025, 1, 2, 16, tzinfo=UTC)
        )

    def test_lazy_computation_modifier_returns_same_results(self):
        """Test that queries with and without lazy computation modifier return the same results."""
        self._create_pageview_events()

        # Query must match the pattern: SELECT uniqExact(person_id), toStartOfDay(timestamp) FROM events
        # WHERE event='$pageview' AND timestamp >= ... AND timestamp < ...
        # GROUP BY toStartOfDay(timestamp)
        query = """
            SELECT uniqExact(person_id),
                toStartOfDay(timestamp) as day
            FROM events
            WHERE event = '$pageview'
                AND timestamp >= '2025-01-01'
                AND timestamp < '2025-01-03'
            GROUP BY toStartOfDay(timestamp)
        """

        # Run without lazy computation modifier
        result_without = execute_hogql_query(
            parse_select(query),
            team=self.team,
        )

        # Run with lazy computation modifier
        result_with = execute_hogql_query(
            parse_select(query),
            team=self.team,
            modifiers=HogQLQueryModifiers(usePreaggregatedIntermediateResults=True),
        )

        # Both should return the same results (order may differ, so compare sorted)
        assert sorted(result_without.results) == sorted(result_with.results)

        # Verify the expected data: Jan 1 has 2 unique users, Jan 2 has 2 unique users (user1 + user3)
        assert len(result_with.results) == 2
        sorted_results = sorted(result_with.results)
        assert sorted_results[0][0] == 2  # 2 unique users on one day
        assert sorted_results[1][0] == 2  # 2 unique users on the other day

        # Verify data exists in lazy-computed table
        lazy_results = sync_execute(
            f"""
            SELECT count()
            FROM {DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE()}
            WHERE team_id = %(team_id)s
            """,
            {"team_id": self.team.id},
        )
        assert lazy_results[0][0] > 0

    def test_trends_query_dau_with_lazy_computation_modifier(self):
        """Test that TrendsQuery with DAU returns same results with and without lazy computation modifier.

        TrendsQuery generates a nested query with count(DISTINCT person_id) which our
        lazy computation pattern supports. The inner query should be transformed to use
        the preaggregation_results table.
        """
        self._create_pageview_events()

        # Run TrendsQuery without lazy computation modifier
        query_without = TrendsQuery(
            series=[EventsNode(name="$pageview", event="$pageview", math=BaseMathType.DAU)],
            dateRange=DateRange(date_from="2025-01-01", date_to="2025-01-02"),
        )
        runner_without = TrendsQueryRunner(team=self.team, query=query_without)
        response_without = runner_without.calculate()

        # Run TrendsQuery with lazy computation modifier
        query_with = TrendsQuery(
            series=[EventsNode(name="$pageview", event="$pageview", math=BaseMathType.DAU)],
            dateRange=DateRange(date_from="2025-01-01", date_to="2025-01-02"),
            modifiers=HogQLQueryModifiers(usePreaggregatedIntermediateResults=True),
        )
        runner_with = TrendsQueryRunner(team=self.team, query=query_with)
        response_with = runner_with.calculate()

        # Both should return the same results
        assert len(response_without.results) == len(response_with.results) == 1
        series_without = response_without.results[0]
        series_with = response_with.results[0]

        assert series_without["days"] == series_with["days"]
        assert series_without["data"] == series_with["data"]
        assert series_without["count"] == series_with["count"]

        # Verify expected data: 2 unique users on Jan 1, 2 unique users on Jan 2
        assert series_with["days"] == ["2025-01-01", "2025-01-02"]
        assert series_with["data"] == [2, 2]

        # Note: TrendsQueryResponse only has `hogql` (not `clickhouse`), and `hogql` is generated
        # before execute_hogql_query runs, so it shows the original AST. The transformation happens
        # inside execute_hogql_query. To verify the transformation worked, we check that
        # lazy-computed rows were created in the table.
        lazy_results = sync_execute(
            f"""
            SELECT count()
            FROM {DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE()}
            WHERE team_id = %(team_id)s
            """,
            {"team_id": self.team.id},
        )
        assert lazy_results[0][0] > 0, "Expected lazy-computed data to be created"

    def test_trends_line_inner_query_format(self):
        """Test the inner query format that TrendsQuery generates for DAU queries.

        This format uses:
        - and() function call instead of AND operator
        - greaterOrEquals() and lessOrEquals() function calls
        - toStartOfInterval(assumeNotNull(toDateTime(...)), toIntervalDay(1)) for date comparison
        - Table alias (events AS e)
        - SAMPLE 1
        - GROUP BY uses alias (day_start) instead of toStartOfDay(timestamp)
        """
        self._create_pageview_events()

        # This is the query format used by TrendsQuery for DAU, with count() replaced by uniqExact(person_id)
        query = """
            SELECT
                uniqExact(person_id) AS total,
                toStartOfDay(timestamp) AS day_start
            FROM events AS e
            SAMPLE 1
            WHERE
                and(
                    greaterOrEquals(timestamp, toStartOfInterval(assumeNotNull(toDateTime('2025-01-01 00:00:00')), toIntervalDay(1))),
                    lessOrEquals(timestamp, assumeNotNull(toDateTime('2025-01-02 23:59:59'))),
                    equals(event, '$pageview')
                )
            GROUP BY day_start
        """

        # Run without lazy computation modifier
        result_without = execute_hogql_query(
            parse_select(query),
            team=self.team,
        )

        # Run with lazy computation modifier
        result_with = execute_hogql_query(
            parse_select(query),
            team=self.team,
            modifiers=HogQLQueryModifiers(usePreaggregatedIntermediateResults=True),
        )

        # Both should return the same results
        assert sorted(result_without.results) == sorted(result_with.results)

        # Verify expected data: 2 unique users on Jan 1, 2 unique users on Jan 2
        assert len(result_with.results) == 2
        sorted_results = sorted(result_with.results, key=lambda r: str(r[1]))  # Sort by day
        assert sorted_results[0][0] == 2  # 2 unique users on Jan 1
        assert sorted_results[1][0] == 2  # 2 unique users on Jan 2

        # Verify the lazy-computed table was used in the generated SQL
        assert result_with.clickhouse and ("preaggregation_results" in result_with.clickhouse), (
            "Expected preaggregation_results table in generated SQL"
        )

        # Verify lazy-computed rows were created in the table
        lazy_results = sync_execute(
            f"""
            SELECT count()
            FROM {DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE()}
            WHERE team_id = %(team_id)s
            """,
            {"team_id": self.team.id},
        )
        assert lazy_results[0][0] > 0, "Expected lazy-computed data to be created"


class TestBuildManualInsertSQL(BaseTest):
    MANUAL_INSERT_QUERY = """
        SELECT
            toStartOfDay(timestamp) as time_window_start,
            [] as breakdown_value,
            uniqExactState(person_id) as uniq_exact_state
        FROM events
        WHERE event = '$pageview'
            AND timestamp >= {time_window_min}
            AND timestamp < {time_window_max}
        GROUP BY time_window_start
    """

    def test_adds_metadata_columns(self):
        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        sql, values = _build_manual_insert_sql(
            team=self.team,
            job=job,
            insert_query=self.MANUAL_INSERT_QUERY,
            table=LazyComputationTable.PREAGGREGATION_RESULTS,
        )

        assert "INSERT INTO preaggregation_results" in sql
        # team_id and job_id are prepended, expires_at is appended
        assert sql.index("team_id") < sql.index("job_id")
        assert sql.index("job_id") < sql.index("time_window_start")
        assert sql.index("time_window_start") < sql.index("expires_at")

    def test_substitutes_time_placeholders(self):
        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        sql, values = _build_manual_insert_sql(
            team=self.team,
            job=job,
            insert_query=self.MANUAL_INSERT_QUERY,
            table=LazyComputationTable.PREAGGREGATION_RESULTS,
        )

        assert "2024-01-01" in sql
        assert "2024-01-02" in sql

    def test_uses_provided_modifiers_when_printing(self):
        # Callers (web analytics session-id-set inserts) pass modifiers that change the
        # execution plan the printer emits; dropping the pass-through would silently
        # revert those inserts to the unoptimized shape while all results stay equal.
        from posthog.schema import HogQLQueryModifiers, SessionTableVersion

        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        sessions_query = """
            SELECT toStartOfHour(sessions.$start_timestamp) AS time_window_start,
                   uniqState(sessions.session_id) AS uniq_sessions_state
            FROM sessions
            WHERE and(
                sessions.$start_timestamp >= {time_window_min},
                sessions.$start_timestamp < {time_window_max},
                sessions.session_id_v7 IN (SELECT DISTINCT events.$session_id_uuid FROM events)
            )
            GROUP BY time_window_start
        """
        modifiers = HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V2, sessionIdPushdown=True)

        with_modifiers, _ = _build_manual_insert_sql(
            team=self.team,
            job=job,
            insert_query=sessions_query,
            table=LazyComputationTable.PREAGGREGATION_RESULTS,
            modifiers=modifiers,
        )
        without_modifiers, _ = _build_manual_insert_sql(
            team=self.team,
            job=job,
            insert_query=sessions_query,
            table=LazyComputationTable.PREAGGREGATION_RESULTS,
        )

        assert "globalIn(raw_sessions.session_id_v7" in with_modifiers
        assert "globalIn(raw_sessions.session_id_v7" not in without_modifiers

    def test_accepts_custom_placeholders(self):
        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        query_with_custom = """
            SELECT
                toStartOfDay(timestamp) as time_window_start,
                [] as breakdown_value,
                uniqExactState(person_id) as uniq_exact_state
            FROM events
            WHERE event = {event_name}
                AND timestamp >= {time_window_min}
                AND timestamp < {time_window_max}
            GROUP BY time_window_start
        """

        sql, values = _build_manual_insert_sql(
            team=self.team,
            job=job,
            insert_query=query_with_custom,
            table=LazyComputationTable.PREAGGREGATION_RESULTS,
            base_placeholders={"event_name": ast.Constant(value="$pageleave")},
        )

        assert "$pageleave" in values.values()


class TestEnsurePrecomputed(ClickhouseTestMixin, BaseTest):
    MANUAL_INSERT_QUERY = """
        SELECT
            toStartOfDay(timestamp) as time_window_start,
            [] as breakdown_value,
            uniqExactState(person_id) as uniq_exact_state
        FROM events
        WHERE event = '$pageview'
            AND timestamp >= {time_window_min}
            AND timestamp < {time_window_max}
        GROUP BY time_window_start
    """

    def test_creates_job_and_returns_job_ids(self):
        result = ensure_precomputed(
            team=self.team,
            insert_query=self.MANUAL_INSERT_QUERY,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
        )

        assert result.ready is True
        assert len(result.job_ids) == 1

        # Verify job was created in PostgreSQL
        job = PreaggregationJob.objects.get(id=result.job_ids[0])
        assert job.status == PreaggregationJob.Status.READY
        assert job.team == self.team

    @parameterized.expand([("unchanged", None), ("versioned", {"classification": "v1"})])
    def test_reuses_existing_jobs(self, _name: str, cache_key_context: dict[str, str] | None) -> None:
        # First call
        first_result = ensure_precomputed(
            team=self.team,
            insert_query=self.MANUAL_INSERT_QUERY,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
        )
        first_job_id = first_result.job_ids[0]

        second_result = ensure_precomputed(
            team=self.team,
            insert_query=self.MANUAL_INSERT_QUERY,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            cache_key_context=cache_key_context,
            modifiers=HogQLQueryModifiers(sessionIdPushdown=True),
        )

        assert len(second_result.job_ids) == 1
        assert (second_result.job_ids[0] == first_job_id) is (cache_key_context is None)

        restored_result = ensure_precomputed(
            team=self.team,
            insert_query=self.MANUAL_INSERT_QUERY,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            run_inserts=False,
        )
        assert restored_result.ready is True
        assert restored_result.job_ids == [first_job_id]

    @parameterized.expand(
        [
            ("not_enforced", False, (2, 23), (2, 27), True, [((2, 23), (2, 27), "band")]),
            # Floor = ceil_day(Feb 20 12:00 + 48h + 2d) = Feb 25; its cap is Mar 25 - 4d = Mar 21.
            ("starts_before_the_floor_misses", True, (2, 23), (2, 27), False, []),
            ("starts_on_the_floor_caps_expiry", True, (2, 25), (2, 27), True, [((2, 25), (2, 27), (3, 21))]),
            ("recent_window_keeps_band_ttl", True, (3, 10), (3, 12), True, [((3, 10), (3, 12), "band")]),
            ("whole_range_before_floor_misses", True, (2, 1), (2, 20), False, []),
        ]
    )
    def test_events_retention_bounds_job_ranges_and_expiry(
        self,
        _name: str,
        enforced: bool,
        start: tuple[int, int],
        end: tuple[int, int],
        expected_ready: bool,
        expected: list[tuple[tuple[int, int], tuple[int, int], tuple[int, int] | str]],
    ) -> None:
        now = datetime(2026, 3, 20, 12, tzinfo=UTC)
        band_ttl = 7 * 24 * 60 * 60
        self.team.event_retention_months = 1
        self.team.save()

        def day(month_day: tuple[int, int]) -> datetime:
            return datetime(2026, *month_day, tzinfo=UTC)

        with override_settings(EVENTS_DATA_RETENTION_ENFORCED=enforced), time_machine.travel(now, tick=False):
            result = ensure_precomputed(
                team=self.team,
                insert_query=self.MANUAL_INSERT_QUERY,
                time_range_start=day(start),
                time_range_end=day(end),
                ttl_seconds=band_ttl,
            )

        assert result.ready is expected_ready
        jobs = PreaggregationJob.objects.filter(id__in=result.job_ids).order_by("time_range_start")
        assert [(j.time_range_start, j.time_range_end, j.expires_at) for j in jobs] == [
            (day(s), day(e), day(x) if isinstance(x, tuple) else now + timedelta(seconds=band_ttl))
            for s, e, x in expected
        ]
        assert PreaggregationJob.objects.filter(team=self.team).count() == len(expected)

    def test_creates_jobs_for_missing_ranges(self):
        # Create job for Jan 1 only
        first_result = ensure_precomputed(
            team=self.team,
            insert_query=self.MANUAL_INSERT_QUERY,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
        )
        jan1_job_id = first_result.job_ids[0]

        # Request Jan 1-3 (Jan 1 exists, Jan 2 missing)
        second_result = ensure_precomputed(
            team=self.team,
            insert_query=self.MANUAL_INSERT_QUERY,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
        )

        # Should have 2 job IDs (Jan 1 reused + Jan 2 created)
        assert len(second_result.job_ids) == 2
        assert jan1_job_id in second_result.job_ids

    def test_accepts_custom_placeholders(self):
        query_with_placeholder = """
            SELECT
                toStartOfDay(timestamp) as time_window_start,
                [] as breakdown_value,
                uniqExactState(person_id) as uniq_exact_state
            FROM events
            WHERE event = {event_name}
                AND timestamp >= {time_window_min}
                AND timestamp < {time_window_max}
            GROUP BY time_window_start
        """

        result = ensure_precomputed(
            team=self.team,
            insert_query=query_with_placeholder,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            placeholders={"event_name": ast.Constant(value="$pageleave")},
        )

        assert result.ready is True
        assert len(result.job_ids) == 1

    @parameterized.expand(
        [
            ("time_window_min",),
            ("time_window_max",),
        ]
    )
    def test_rejects_reserved_placeholder_names(self, reserved_name):
        with pytest.raises(ValueError, match="Cannot use reserved placeholder names"):
            ensure_precomputed(
                team=self.team,
                insert_query=self.MANUAL_INSERT_QUERY,
                time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                placeholders={reserved_name: ast.Constant(value="should_fail")},
            )

    def test_dict_ttl_creates_jobs_with_varying_expiry(self):
        now = django_timezone.now()
        today_start = datetime(now.year, now.month, now.day, tzinfo=UTC)

        result = ensure_precomputed(
            team=self.team,
            insert_query=self.MANUAL_INSERT_QUERY,
            time_range_start=today_start - timedelta(days=3),
            time_range_end=today_start + timedelta(days=1),
            ttl_seconds={
                "0d": 15 * 60,  # today (0 days ago)
                "7d": 24 * 60 * 60,  # last 7 days
                "default": 7 * 24 * 60 * 60,
            },
        )

        assert result.ready is True
        jobs = list(PreaggregationJob.objects.filter(id__in=result.job_ids).order_by("time_range_start"))
        assert len(jobs) >= 2

        # Today's job should have a much shorter TTL than older jobs
        today_jobs = [j for j in jobs if j.time_range_start >= today_start]
        older_jobs = [j for j in jobs if j.time_range_start < today_start]

        for j in today_jobs:
            assert j.expires_at is not None
            ttl = (j.expires_at - j.created_at).total_seconds()
            assert ttl < 1000

        for j in older_jobs:
            assert j.expires_at is not None
            ttl = (j.expires_at - j.created_at).total_seconds()
            assert ttl > 80000

    def test_dict_ttl_with_non_utc_timezone(self):
        self.team.timezone = "Pacific/Tongatapu"
        self.team.save()

        now = django_timezone.now()
        today_utc = datetime(now.year, now.month, now.day, tzinfo=UTC)

        ttl_dict = {
            "0d": 15 * 60,
            "7d": 24 * 60 * 60,
            "default": 7 * 24 * 60 * 60,
        }

        result = ensure_precomputed(
            team=self.team,
            insert_query=self.MANUAL_INSERT_QUERY,
            time_range_start=today_utc - timedelta(days=10),
            time_range_end=today_utc + timedelta(days=1),
            ttl_seconds=ttl_dict,
        )

        assert result.ready is True
        jobs = list(PreaggregationJob.objects.filter(id__in=result.job_ids))
        assert len(jobs) >= 2

        # Verify each job's TTL matches the timezone-aware schedule
        expected_schedule = parse_ttl_schedule(ttl_dict, team_timezone="Pacific/Tongatapu")
        for job in jobs:
            assert job.expires_at is not None
            expected_ttl = expected_schedule.get_ttl(job.time_range_start)
            actual_ttl = (job.expires_at - job.created_at).total_seconds()
            assert abs(actual_ttl - expected_ttl) < 10, (
                f"Job {job.time_range_start}: expected TTL ~{expected_ttl}, got {actual_ttl}"
            )

    def test_sentinel_placeholders_produce_stable_hash(self):
        query = """
            SELECT
                toStartOfDay(timestamp) as time_window_start,
                [] as breakdown_value,
                uniqExactState(person_id) as uniq_exact_state
            FROM events
            WHERE event = '$pageview'
                AND timestamp >= {time_window_min}
                AND timestamp < {time_window_max}
                AND timestamp <= {my_date}
            GROUP BY time_window_start
        """

        first = ensure_precomputed(
            team=self.team,
            insert_query=query,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            placeholders={"my_date": ast.Constant(value=datetime(2024, 1, 5, 12, 0, 0, tzinfo=UTC))},
            sentinel_placeholders={"my_date"},
        )
        second = ensure_precomputed(
            team=self.team,
            insert_query=query,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            placeholders={"my_date": ast.Constant(value=datetime(2024, 1, 5, 12, 0, 30, tzinfo=UTC))},
            sentinel_placeholders={"my_date"},
        )

        assert first.ready is True
        assert second.ready is True
        assert second.job_ids[0] == first.job_ids[0]

    def test_non_sentinel_placeholder_change_produces_different_hash(self):
        query = """
            SELECT
                toStartOfDay(timestamp) as time_window_start,
                [] as breakdown_value,
                uniqExactState(person_id) as uniq_exact_state
            FROM events
            WHERE event = {event_name}
                AND timestamp >= {time_window_min}
                AND timestamp < {time_window_max}
                AND timestamp <= {my_date}
            GROUP BY time_window_start
        """

        first = ensure_precomputed(
            team=self.team,
            insert_query=query,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            placeholders={
                "event_name": ast.Constant(value="$pageview"),
                "my_date": ast.Constant(value=datetime(2024, 1, 5, tzinfo=UTC)),
            },
            sentinel_placeholders={"my_date"},
        )
        second = ensure_precomputed(
            team=self.team,
            insert_query=query,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            placeholders={
                "event_name": ast.Constant(value="$pageleave"),
                "my_date": ast.Constant(value=datetime(2024, 1, 5, tzinfo=UTC)),
            },
            sentinel_placeholders={"my_date"},
        )

        assert first.job_ids[0] != second.job_ids[0]

    def test_sentinel_placeholders_must_exist_in_placeholders(self):
        with pytest.raises(ValueError, match="must also be present in placeholders"):
            ensure_precomputed(
                team=self.team,
                insert_query=self.MANUAL_INSERT_QUERY,
                time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                placeholders={},
                sentinel_placeholders={"nonexistent"},
            )


class TestParseTtlSchedule(SimpleTestCase):
    def test_int_returns_schedule_with_no_rules(self):
        schedule = parse_ttl_schedule(3600)
        assert schedule.rules == []
        assert schedule.default_ttl_seconds == 3600

    def test_dict_with_default_key(self):
        schedule = parse_ttl_schedule({"default": 999})
        assert schedule.rules == []
        assert schedule.default_ttl_seconds == 999

    def test_dict_with_relative_day_keys(self):
        schedule = parse_ttl_schedule({"1d": 60, "7d": 3600, "default": 86400})
        assert schedule.default_ttl_seconds == 86400
        assert len(schedule.rules) == 2
        # Rules sorted by cutoff descending (most recent first)
        assert schedule.rules[0][1] == 60  # 1d rule
        assert schedule.rules[1][1] == 3600  # 7d rule
        assert schedule.rules[0][0] > schedule.rules[1][0]

    def test_dict_with_iso_date_key(self):
        schedule = parse_ttl_schedule({"2024-06-15": 120, "default": 86400})
        assert len(schedule.rules) == 1
        cutoff = schedule.rules[0][0]
        assert cutoff.year == 2024
        assert cutoff.month == 6
        assert cutoff.day == 15
        assert schedule.rules[0][1] == 120

    def test_get_ttl_returns_matching_rule(self):
        now = django_timezone.now()
        schedule = TtlSchedule(
            rules=[
                (now - timedelta(days=1), 60),
                (now - timedelta(days=7), 3600),
            ],
            default_ttl_seconds=86400,
        )
        # Recent window matches first rule
        assert schedule.get_ttl(now) == 60
        # Window from 3 days ago matches second rule
        assert schedule.get_ttl(now - timedelta(days=3)) == 3600
        # Window from 30 days ago matches default
        assert schedule.get_ttl(now - timedelta(days=30)) == 86400

    def test_non_utc_timezone_shifts_cutoffs(self):
        schedule_utc = parse_ttl_schedule({"1d": 60, "default": 86400}, team_timezone="UTC")
        schedule_tongatapu = parse_ttl_schedule({"1d": 60, "default": 86400}, team_timezone="Pacific/Tongatapu")
        # UTC+13: "today" starts at a different UTC time, shifting the cutoff.
        # The diff is ~11-13h depending on time of day (because "yesterday"
        # in UTC vs Tongatapu may be a different calendar day).
        utc_cutoff = schedule_utc.rules[0][0]
        tongatapu_cutoff = schedule_tongatapu.rules[0][0]
        diff_hours = abs((utc_cutoff - tongatapu_cutoff).total_seconds()) / 3600
        assert 10 < diff_hours < 15

    def test_dict_without_default_key_uses_builtin_default(self):
        schedule = parse_ttl_schedule({"7d": 3600})
        assert len(schedule.rules) == 1
        assert schedule.rules[0][1] == 3600
        # Falls back to DEFAULT_TTL_SECONDS (7 days = 604800)
        assert schedule.default_ttl_seconds == 7 * 24 * 60 * 60

    def test_get_ttl_with_cross_timezone_cutoffs(self):
        # Cutoff in Tongatapu (UTC+13): "0d" = start of today in local time
        schedule = parse_ttl_schedule({"0d": 60, "default": 86400}, team_timezone="Pacific/Tongatapu")
        tongatapu_today_start = schedule.rules[0][0]

        # A UTC-midnight window that falls BEFORE the Tongatapu cutoff should get default TTL.
        # In Tongatapu, UTC midnight is 1pm local time — so a UTC window starting at
        # yesterday-midnight is "yesterday" in Tongatapu → default TTL, not the "today" TTL.
        utc_yesterday = tongatapu_today_start - timedelta(hours=1)
        assert schedule.get_ttl(utc_yesterday) == 86400

        # A window at or after the cutoff gets the short TTL
        assert schedule.get_ttl(tongatapu_today_start) == 60
        assert schedule.get_ttl(tongatapu_today_start + timedelta(hours=5)) == 60

    @parameterized.expand(
        [
            ("empty_string", "", "Unrecognized TTL schedule key"),
            ("random_word", "invalid", "Unrecognized TTL schedule key"),
            ("number_only", "123", "Unrecognized TTL schedule key"),
            ("special_chars", "!@#", "Unrecognized TTL schedule key"),
        ]
    )
    def test_rejects_invalid_keys(self, name, key, expected_error):
        with pytest.raises(ValueError, match=expected_error):
            parse_ttl_schedule({key: 3600})

    @parameterized.expand(
        [
            ("zero_ttl", {"7d": 0}),
            ("negative_ttl", {"7d": -100}),
            ("zero_default", {"default": 0}),
            ("negative_default", {"default": -1}),
            ("negative_int", -60),
            ("zero_int", 0),
        ]
    )
    def test_rejects_non_positive_ttl_values(self, name, ttl):
        with pytest.raises(ValueError, match="must be positive"):
            parse_ttl_schedule(ttl)

    @parameterized.expand(
        [
            ("zero_empty_ttl", {"empty_result_ttl_seconds": 0}),
            ("negative_empty_ttl", {"empty_result_ttl_seconds": -60}),
            ("zero_max_age", {"empty_result_max_age_seconds": 0}),
            ("negative_max_age", {"empty_result_max_age_seconds": -60}),
            ("zero_source_change_max_age", {"source_change_max_age_seconds": 0}),
            ("zero_jitter", {"default_ttl_jitter_seconds": 0}),
            ("negative_jitter", {"default_ttl_jitter_seconds": -60}),
        ]
    )
    def test_rejects_non_positive_optional_settings(self, name, kwargs):
        # Validated like every sibling TTL: 0 would expire a job the moment it is created.
        with pytest.raises(ValueError, match="must be positive"):
            parse_ttl_schedule(3600, **kwargs)

    def test_carries_empty_result_settings(self):
        schedule = parse_ttl_schedule(
            {"default": 3600}, "UTC", empty_result_ttl_seconds=600, empty_result_max_age_seconds=86400
        )
        assert schedule.empty_result_ttl_seconds == 600
        assert schedule.empty_result_max_age_seconds == 86400

        uncapped = parse_ttl_schedule(3600)
        assert uncapped.empty_result_ttl_seconds is None
        assert uncapped.empty_result_max_age_seconds is None

    def test_carries_default_ttl_jitter(self):
        schedule = parse_ttl_schedule({"default": 3600}, "UTC", default_ttl_jitter_seconds=600)
        assert schedule.default_ttl_jitter_seconds == 600
        assert parse_ttl_schedule(3600, default_ttl_jitter_seconds=600).default_ttl_jitter_seconds == 600
        assert parse_ttl_schedule(3600).default_ttl_jitter_seconds is None

    def test_jittered_ttl_is_deterministic_and_spread_within_the_default_band(self):
        now = django_timezone.now()
        jitter = 14 * 24 * 60 * 60
        schedule = TtlSchedule(
            rules=[(now - timedelta(days=1), 60)],
            default_ttl_seconds=86400,
            default_ttl_jitter_seconds=jitter,
        )
        windows = [now - timedelta(days=30 + i) for i in range(20)]
        first = [schedule.get_ttl(w, jittered=True) for w in windows]
        second = [schedule.get_ttl(w, jittered=True) for w in windows]
        assert first == second
        assert all(86400 <= ttl < 86400 + jitter for ttl in first)
        assert len(set(first)) > 1
        assert schedule.get_ttl(now, jittered=True) == 60
        assert all(schedule.get_ttl(w) == 86400 for w in windows)

    def test_jittered_ttl_without_jitter_configured_is_the_band_ttl(self):
        schedule = TtlSchedule(rules=[], default_ttl_seconds=86400)
        assert schedule.get_ttl(django_timezone.now() - timedelta(days=30), jittered=True) == 86400


class TestSplitRangesByTtl(SimpleTestCase):
    def test_single_range_uniform_ttl(self):
        schedule = TtlSchedule.from_seconds(3600)
        ranges = [(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC))]
        result = split_ranges_by_ttl(ranges, schedule)
        assert result == [(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC), 3600)]

    def test_range_splits_at_ttl_boundary(self):
        now = django_timezone.now()
        # 2 days ago is the boundary: recent gets 60s TTL, older gets 3600s
        cutoff = datetime(now.year, now.month, now.day, tzinfo=UTC) - timedelta(days=1)
        schedule = TtlSchedule(rules=[(cutoff, 60)], default_ttl_seconds=3600)

        # Range spanning the boundary
        range_start = cutoff - timedelta(days=2)
        range_end = cutoff + timedelta(days=2)
        result = split_ranges_by_ttl([(range_start, range_end)], schedule)

        assert len(result) == 2
        # First chunk: older days with default TTL
        assert result[0][2] == 3600
        assert result[0][0] == range_start
        assert result[0][1] == cutoff
        # Second chunk: recent days with short TTL
        assert result[1][2] == 60
        assert result[1][0] == cutoff

    def test_empty_ranges(self):
        schedule = TtlSchedule.from_seconds(3600)
        assert split_ranges_by_ttl([], schedule) == []

    def test_multiple_ranges_split_independently(self):
        schedule = TtlSchedule.from_seconds(3600)
        ranges = [
            (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC)),
            (datetime(2024, 1, 5, tzinfo=UTC), datetime(2024, 1, 7, tzinfo=UTC)),
        ]
        result = split_ranges_by_ttl(ranges, schedule)
        assert len(result) == 2
        assert result[0] == (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC), 3600)
        assert result[1] == (datetime(2024, 1, 5, tzinfo=UTC), datetime(2024, 1, 7, tzinfo=UTC), 3600)


class TestWrittenRows(SimpleTestCase):
    """`sync_execute` only swaps an INSERT's result for the `written_rows` counter when that
    counter is nonzero, so the driver's passthrough result is how a zero-row insert shows up."""

    def test_int_result_is_the_row_count(self):
        assert _written_rows(42) == 42

    def test_passthrough_driver_result_means_zero_rows(self):
        assert _written_rows([]) == 0
        assert _written_rows(None) == 0


class TestComputationExecutor(SimpleTestCase):
    def test_executor_with_custom_settings(self):
        default_executor = LazyComputationExecutor()
        assert default_executor.wait_timeout_seconds == DEFAULT_WAIT_TIMEOUT_SECONDS
        assert default_executor.poll_interval_seconds == DEFAULT_POLL_INTERVAL_SECONDS
        assert default_executor.max_retries == DEFAULT_RETRIES
        assert default_executor.ttl_schedule == DEFAULT_TTL_SCHEDULE

        custom_schedule = TtlSchedule.from_seconds(3600)
        custom_executor = LazyComputationExecutor(
            wait_timeout_seconds=60.0,
            poll_interval_seconds=0.5,
            max_retries=5,
            ttl_schedule=custom_schedule,
        )
        assert custom_executor.wait_timeout_seconds == 60.0
        assert custom_executor.poll_interval_seconds == 0.5
        assert custom_executor.max_retries == 5
        assert custom_executor.ttl_schedule.default_ttl_seconds == 3600


class TestRaceConditionHandling(BaseTest):
    def _make_computation_query(self) -> ast.SelectQuery:
        s = parse_select(
            """
            SELECT
                toStartOfDay(timestamp) as time_window_start,
                [] as breakdown_value,
                uniqExactState(person_id) as uniq_exact_state
            FROM events
            WHERE event = '$pageview'
            GROUP BY time_window_start
            """
        )
        assert isinstance(s, ast.SelectQuery)
        return s

    def test_lost_create_race_loops_back_and_picks_up_pending_job(self):
        query = self._make_computation_query()
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )
        query_hash = compute_query_hash(query_info)

        executor = LazyComputationExecutor(wait_timeout_seconds=2.0, poll_interval_seconds=0.05)

        # Another executor already created a PENDING job for this range
        existing_pending = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        def mock_wait(pubsub, duration):
            existing_pending.status = PreaggregationJob.Status.READY
            existing_pending.computed_at = django_timezone.now()
            existing_pending.save()
            return {"type": b"message", "channel": job_channel(existing_pending.id).encode(), "data": b"ready"}

        with (
            patch(
                "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.create_lazy_computation_job",
                return_value=None,
            ),
            patch(
                "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.find_existing_jobs",
                side_effect=[
                    [],  # First call: miss the job (race window)
                    [existing_pending],  # Second call: find it as PENDING after losing the create race
                    [existing_pending],  # Third call (in loop): find it as READY, no pending → break
                    [existing_pending],  # Fourth call: final collection after loop
                ],
            ),
            patch.object(executor, "_wait_for_notification", side_effect=mock_wait),
            patch(
                "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.time.sleep"
            ) as mock_sleep,
        ):
            result = executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 2, tzinfo=UTC),
                run_insert=lambda t, j: None,
            )

        assert result.ready is True
        assert existing_pending.id in result.job_ids
        # A single lost race must not pace: the rescan finds the winner's row,
        # so any sleep here is pure added latency on the fan-out path.
        mock_sleep.assert_not_called()

    def test_for_loop_creates_duplicate_after_peer_completes_mid_loop(self):
        """Wasted-INSERT pattern under concurrent first-readers — documented in CONSISTENCY.md.

        The executor's `for range in ttl_ranges` loop iterates over a snapshot of
        missing ranges computed once per while-loop tick. If a peer thread marks
        a job READY for a later range *while* this thread is mid-loop, the
        partial unique index `WHERE status='pending'` no longer blocks our
        CREATE — and we end up with a second READY job for a range already
        covered by the peer.

        `filter_overlapping_jobs` keeps reads consistent (it picks the most
        recently created READY per range), so this is a wasted-INSERT cost
        rather than a correctness bug.
        """
        query = self._make_computation_query()
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )
        query_hash = compute_query_hash(query_info)

        range_a_start = datetime(2024, 1, 1, tzinfo=UTC)
        range_b_start = datetime(2024, 1, 2, tzinfo=UTC)
        range_b_end = datetime(2024, 1, 3, tzinfo=UTC)

        # Distinct TTLs so split_ranges_by_ttl keeps the two days as separate
        # for-loop iterations — matches the today/yesterday/7-day shape that
        # web_overview_lazy_precompute uses in prod.
        schedule = TtlSchedule(
            rules=[(range_b_start, 100)],  # range_b: 100s
            default_ttl_seconds=200,  # range_a: 200s
        )

        # Simulate the peer thread by injecting a fresh READY job for range_b
        # *during* this executor's insert for range_a — the moment the partial
        # unique index releases its hold on range_b would be when the peer
        # marks its own job READY.
        peer_ready: list[PreaggregationJob] = []

        def mock_insert_with_peer(team, job):
            if job.time_range_start == range_a_start:
                peer_job = PreaggregationJob.objects.create(
                    team=self.team,
                    query_hash=query_hash,
                    time_range_start=range_b_start,
                    time_range_end=range_b_end,
                    status=PreaggregationJob.Status.READY,
                    computed_at=django_timezone.now(),
                    expires_at=django_timezone.now() + timedelta(days=7),
                )
                peer_ready.append(peer_job)

        executor = LazyComputationExecutor(
            wait_timeout_seconds=2.0,
            poll_interval_seconds=0.05,
            ttl_schedule=schedule,
        )
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=range_a_start,
            end=range_b_end,
            run_insert=mock_insert_with_peer,
        )

        # Peer injection happened exactly once
        assert len(peer_ready) == 1

        # Two READY jobs exist for range_b — the peer's and ours from iter 2
        jobs_for_b = PreaggregationJob.objects.filter(
            team=self.team,
            query_hash=query_hash,
            time_range_start=range_b_start,
            time_range_end=range_b_end,
            status=PreaggregationJob.Status.READY,
        )
        assert jobs_for_b.count() == 2, (
            "Expected wasted duplicate READY job for range_b — see CONSISTENCY.md "
            "section 'Concurrent first-readers: redundant INSERTs (by design)'"
        )

        # filter_overlapping_jobs picks the most-recently-created READY per
        # range, so the duplicate is invisible to the read path.
        assert result.ready
        our_b_job = jobs_for_b.exclude(id=peer_ready[0].id).first()
        assert our_b_job is not None
        assert our_b_job.id in result.job_ids
        assert peer_ready[0].id not in result.job_ids, "filter_overlapping_jobs should drop the older peer READY job"

    def test_unique_constraint_prevents_duplicate_pending_jobs(self):
        query = self._make_computation_query()
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )
        query_hash = compute_query_hash(query_info)

        # Create a PENDING job directly
        PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        # Attempting to create another should raise IntegrityError
        with pytest.raises(IntegrityError):
            PreaggregationJob.objects.create(
                team=self.team,
                query_hash=query_hash,
                time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                status=PreaggregationJob.Status.PENDING,
                expires_at=django_timezone.now() + timedelta(days=7),
            )


class TestComputationExecutorExecute(BaseTest):
    def _make_query_info(self) -> tuple[LazyComputationQuery, str]:
        s = parse_select(
            """
            SELECT
                toStartOfDay(timestamp) as time_window_start,
                [] as breakdown_value,
                uniqExactState(person_id) as uniq_exact_state
            FROM events
            WHERE event = '$pageview'
            GROUP BY time_window_start
            """
        )
        assert isinstance(s, ast.SelectQuery)
        qi = LazyComputationQuery(query=s, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC")
        return qi, compute_query_hash(qi)

    def test_retention_cap_expiring_mid_build_returns_a_miss(self) -> None:
        # Floor = ceil_day(Feb 20 23:59:30 + 48h + 2d) = Feb 25, whose cap (Mar 21 00:00) is 30s ahead of now.
        now = datetime(2026, 3, 20, 23, 59, 30, tzinfo=UTC)
        query_info, _ = self._make_query_info()
        inserts = 0

        with time_machine.travel(now, tick=False) as traveller:

            def insert_crossing_the_cap(_team: object, _job: object) -> int:
                nonlocal inserts
                inserts += 1
                traveller.shift(60)
                return 1

            result = LazyComputationExecutor(
                events_retention_months=1, wait_timeout_seconds=5.0, poll_interval_seconds=0.05
            ).execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2026, 2, 25, tzinfo=UTC),
                end=datetime(2026, 2, 26, tzinfo=UTC),
                run_insert=insert_crossing_the_cap,
            )

        assert result.ready is False
        assert inserts == 1
        assert PreaggregationJob.objects.filter(team=self.team).count() == 1

    # --- Happy path ---

    def test_returns_immediately_when_all_ranges_ready(self):
        query_info, query_hash = self._make_query_info()

        computed_at = django_timezone.now() - timedelta(minutes=30)
        ready_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
            computed_at=computed_at,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        executor = LazyComputationExecutor()
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        assert ready_job.id in result.job_ids
        assert result.computed_at == computed_at
        assert result.served_windows == (
            ServedWindow(
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 2, tzinfo=UTC),
                computed_at=computed_at,
                job_id=ready_job.id,
            ),
        )

    def test_inserts_missing_ranges_and_returns_all_job_ids(self):
        query_info, query_hash = self._make_query_info()

        executor = LazyComputationExecutor()
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 3, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        # Contiguous daily windows [Jan 1, Jan 2) + [Jan 2, Jan 3) are merged into one job
        assert len(result.job_ids) == 1

    def test_respects_custom_ttl(self):
        query_info, _ = self._make_query_info()

        one_hour = 60 * 60
        executor = LazyComputationExecutor(ttl_schedule=TtlSchedule.from_seconds(one_hour))
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        job = PreaggregationJob.objects.get(id=result.job_ids[0])
        assert job.expires_at is not None
        time_diff = (job.expires_at - django_timezone.now()).total_seconds()
        assert one_hour - 100 < time_diff < one_hour + 100

    # --- Empty inserts ---
    #
    # A job that writes no rows is only provisionally computed: the source may have had no
    # activity, or it may not have been synced through the window yet. Coverage keys on the job
    # existing rather than on rows existing, so an empty job holding a full band TTL freezes the
    # window at zero even after the data lands. Callers that read a source which can lag opt into
    # a capped TTL for that case.

    LONG_TTL = 7 * 24 * 60 * 60
    EMPTY_TTL = 6 * 60 * 60

    def _expires_in_seconds(self, job_id) -> float:
        job = PreaggregationJob.objects.get(id=job_id)
        assert job.expires_at is not None
        return (job.expires_at - django_timezone.now()).total_seconds()

    def _execute_with_insert(self, run_insert, ttl_schedule) -> LazyComputationResult:
        query_info, _ = self._make_query_info()
        return LazyComputationExecutor(ttl_schedule=ttl_schedule).execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=run_insert,
        )

    def test_zero_row_insert_caps_ttl_when_opted_in(self):
        result = self._execute_with_insert(
            lambda t, j: 0,
            TtlSchedule.from_seconds(self.LONG_TTL, empty_result_ttl_seconds=self.EMPTY_TTL),
        )

        assert result.ready is True
        assert abs(self._expires_in_seconds(result.job_ids[0]) - self.EMPTY_TTL) < 100

    def test_zero_row_insert_keeps_band_ttl_when_not_opted_in(self):
        # Shared infrastructure: a caller whose source can't lag (event tables) is unaffected.
        result = self._execute_with_insert(lambda t, j: 0, TtlSchedule.from_seconds(self.LONG_TTL))

        assert result.ready is True
        assert abs(self._expires_in_seconds(result.job_ids[0]) - self.LONG_TTL) < 100

    def test_zero_row_insert_does_not_lengthen_a_shorter_ttl(self):
        one_hour = 60 * 60
        result = self._execute_with_insert(
            lambda t, j: 0,
            TtlSchedule.from_seconds(one_hour, empty_result_ttl_seconds=self.EMPTY_TTL),
        )

        assert result.ready is True
        # The cap is a ceiling, not a floor — today's short band must still come back sooner.
        assert abs(self._expires_in_seconds(result.job_ids[0]) - one_hour) < 100

    def test_productive_insert_keeps_the_band_ttl(self):
        result = self._execute_with_insert(
            lambda t, j: 42,
            TtlSchedule.from_seconds(self.LONG_TTL, empty_result_ttl_seconds=self.EMPTY_TTL),
        )

        assert result.ready is True
        assert abs(self._expires_in_seconds(result.job_ids[0]) - self.LONG_TTL) < 100

    def test_insert_that_cannot_report_a_row_count_keeps_the_band_ttl(self):
        # Returning None isn't a claim that the window was empty, so leave the TTL alone.
        result = self._execute_with_insert(
            lambda t, j: None,
            TtlSchedule.from_seconds(self.LONG_TTL, empty_result_ttl_seconds=self.EMPTY_TTL),
        )

        assert result.ready is True
        assert abs(self._expires_in_seconds(result.job_ids[0]) - self.LONG_TTL) < 100

    def test_empty_window_older_than_the_max_age_keeps_the_band_ttl(self):
        # Past the horizon a sync could deliver in, empty means empty. Re-capping forever would
        # turn the long band into a rescan of history that will never change. The fixed 2024
        # window the helper uses is far outside any sane max age.
        result = self._execute_with_insert(
            lambda t, j: 0,
            TtlSchedule.from_seconds(
                self.LONG_TTL,
                empty_result_ttl_seconds=self.EMPTY_TTL,
                empty_result_max_age_seconds=14 * 24 * 60 * 60,
            ),
        )

        assert result.ready is True
        assert abs(self._expires_in_seconds(result.job_ids[0]) - self.LONG_TTL) < 100

    def test_empty_window_inside_the_max_age_is_still_capped(self):
        query_info, _ = self._make_query_info()
        # A window that ended an hour ago is well inside the horizon.
        end = django_timezone.now()
        result = LazyComputationExecutor(
            ttl_schedule=TtlSchedule.from_seconds(
                self.LONG_TTL,
                empty_result_ttl_seconds=self.EMPTY_TTL,
                empty_result_max_age_seconds=14 * 24 * 60 * 60,
            )
        ).execute(
            team=self.team,
            query_info=query_info,
            start=end - timedelta(hours=1),
            end=end,
            run_insert=lambda t, j: 0,
        )

        assert result.ready is True
        assert abs(self._expires_in_seconds(result.job_ids[0]) - self.EMPTY_TTL) < 100

    def test_max_age_alone_does_not_cap_anything(self):
        # The horizon only bounds an opt-in that must still be made explicitly.
        result = self._execute_with_insert(
            lambda t, j: 0,
            TtlSchedule.from_seconds(self.LONG_TTL, empty_result_max_age_seconds=14 * 24 * 60 * 60),
        )

        assert result.ready is True
        assert abs(self._expires_in_seconds(result.job_ids[0]) - self.LONG_TTL) < 100

    def test_short_ttl_does_not_infinite_loop(self):
        query_info, _ = self._make_query_info()

        executor = LazyComputationExecutor(ttl_schedule=TtlSchedule.from_seconds(60), wait_timeout_seconds=5.0)
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        job = PreaggregationJob.objects.get(id=result.job_ids[0])
        assert job.expires_at is not None
        time_diff = (job.expires_at - django_timezone.now()).total_seconds()
        assert 0 < time_diff < 120

    # --- Freshness filtering ---

    def test_stale_ready_job_is_recomputed(self):
        query_info, query_hash = self._make_query_info()

        # Create a READY job that was created 2 hours ago with a 1-hour schedule TTL
        stale_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
            expires_at=django_timezone.now() + timedelta(days=5),
        )
        PreaggregationJob.objects.filter(id=stale_job.id).update(
            created_at=django_timezone.now() - timedelta(hours=2),
        )

        one_hour = 60 * 60
        executor = LazyComputationExecutor(ttl_schedule=TtlSchedule.from_seconds(one_hour))
        insert_count = [0]

        def counting_insert(t, j):
            insert_count[0] += 1

        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=counting_insert,
        )

        assert result.ready is True
        # A new job was created (stale one was filtered out)
        assert insert_count[0] == 1
        assert stale_job.id not in result.job_ids

    @parameterized.expand(
        [
            # Job computed mid-window (before window_end + lag): its session metrics were
            # still in motion, so a long band TTL must not keep it — it recomputes once settled.
            ("computed_before_window_settled", False),
            # Job computed after the window settled: complete data, keeps the full band TTL.
            ("computed_after_window_settled", True),
        ]
    )
    def test_settling_period_caps_freshness_of_in_motion_jobs(self, _name: str, expect_reused: bool) -> None:
        query_info, query_hash = self._make_query_info()

        now = django_timezone.now()
        # UTC-day-aligned window (the executor decomposes ranges at day boundaries) that
        # ended 2 days ago; with a 24h finality lag its data became final 1 day ago.
        window_end = datetime(now.year, now.month, now.day, tzinfo=UTC) - timedelta(days=2)
        window_start = window_end - timedelta(days=1)
        created_at = window_end - timedelta(hours=12) if not expect_reused else now - timedelta(hours=1)

        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=window_start,
            time_range_end=window_end,
            status=PreaggregationJob.Status.READY,
            expires_at=now + timedelta(days=5),
        )
        PreaggregationJob.objects.filter(id=job.id).update(created_at=created_at)

        schedule = TtlSchedule(rules=[], default_ttl_seconds=5 * 24 * 60 * 60, settling_period_seconds=24 * 60 * 60)
        insert_count = [0]

        result = LazyComputationExecutor(ttl_schedule=schedule).execute(
            team=self.team,
            query_info=query_info,
            start=window_start,
            end=window_end,
            run_insert=lambda t, j: insert_count.__setitem__(0, insert_count[0] + 1),
        )

        assert result.ready is True
        if expect_reused:
            assert job.id in result.job_ids
            assert insert_count[0] == 0
        else:
            assert job.id not in result.job_ids
            assert insert_count[0] == 1

    @parameterized.expand(
        [
            ("source_changed_after_the_build", timedelta(hours=1), 1, True, 1, False),
            ("source_changed_before_the_build", timedelta(hours=-1), 1, True, 0, False),
            ("window_older_than_the_max_age", timedelta(hours=1), 10, True, 0, False),
            ("check_only_reader_within_grace", timedelta(hours=1), 1, False, 0, True),
        ]
    )
    def test_source_change_ends_freshness_of_earlier_jobs(
        self,
        _name: str,
        changed_after_build: timedelta,
        window_age_days: int,
        run_inserts: bool,
        expected_inserts: int,
        expected_stale: bool,
    ) -> None:
        query_info, query_hash = self._make_query_info()

        now = django_timezone.now()
        window_end = datetime(now.year, now.month, now.day, tzinfo=UTC) - timedelta(days=window_age_days)
        window_start = window_end - timedelta(days=1)
        created_at = now - timedelta(hours=2)

        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=window_start,
            time_range_end=window_end,
            status=PreaggregationJob.Status.READY,
            expires_at=now + timedelta(days=5),
        )
        PreaggregationJob.objects.filter(id=job.id).update(created_at=created_at)

        schedule = TtlSchedule(
            rules=[],
            default_ttl_seconds=5 * 24 * 60 * 60,
            source_changed_at=created_at + changed_after_build,
            source_change_max_age_seconds=3 * 24 * 60 * 60,
        )
        insert_count = [0]

        result = LazyComputationExecutor(
            ttl_schedule=schedule,
            run_inserts=run_inserts,
            stale_while_revalidate_seconds=None if run_inserts else 6 * 60 * 60,
        ).execute(
            team=self.team,
            query_info=query_info,
            start=window_start,
            end=window_end,
            run_insert=lambda t, j: insert_count.__setitem__(0, insert_count[0] + 1),
        )

        assert result.ready is True
        assert insert_count[0] == expected_inserts
        assert result.stale is expected_stale
        assert (job.id in result.job_ids) is (expected_inserts == 0)

    @parameterized.expand(
        [
            ("default_policy", False, None, True),
            ("invalidated", True, None, False),
            ("invalidated_with_grace", True, 6 * 60 * 60, False),
        ]
    )
    def test_future_job_invalidation_is_opt_in(
        self, _name: str, invalidate: bool, grace: int | None, expected_ready: bool
    ) -> None:
        query_info, _ = self._make_query_info()
        start = datetime(2026, 9, 11, tzinfo=UTC)
        end = start + timedelta(days=1)
        schedule = parse_ttl_schedule(2 * 60 * 60, invalidate_at_window_start=invalidate)
        with time_machine.travel(start - timedelta(minutes=25), tick=False) as clock:
            warmed = LazyComputationExecutor(ttl_schedule=schedule).execute(
                team=self.team, query_info=query_info, start=start, end=end, run_insert=lambda t, j: 0
            )
            assert warmed.ready
            clock.shift(timedelta(minutes=25))
            cached = LazyComputationExecutor(
                ttl_schedule=schedule, run_inserts=False, stale_while_revalidate_seconds=grace
            ).execute(team=self.team, query_info=query_info, start=start, end=end, run_insert=lambda t, j: 0)
            assert cached.ready is expected_ready
            assert cached.job_ids == (warmed.job_ids if expected_ready else [])

    @parameterized.expand(
        [
            # Expired 1h ago (created 2h ago, 1h TTL) — within the 6h grace: served as-is.
            ("within_grace", 1, True),
            # Expired 9h ago — beyond the 6h grace: the normal recompute path runs.
            ("beyond_grace", 9, False),
        ]
    )
    def test_stale_ready_job_served_within_stale_while_revalidate(
        self, _name: str, expired_hours_ago: int, served: bool
    ) -> None:
        query_info, query_hash = self._make_query_info()

        stale_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
            expires_at=django_timezone.now() - timedelta(hours=expired_hours_ago),
        )
        PreaggregationJob.objects.filter(id=stale_job.id).update(
            created_at=django_timezone.now() - timedelta(hours=expired_hours_ago + 1),
        )

        executor = LazyComputationExecutor(
            ttl_schedule=TtlSchedule.from_seconds(60 * 60), stale_while_revalidate_seconds=6 * 60 * 60
        )
        insert_count = [0]

        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: insert_count.__setitem__(0, insert_count[0] + 1),
        )

        assert result.ready is True
        if served:
            assert result.stale is True
            assert result.job_ids == [stale_job.id]
            assert [(w.start, w.end) for w in result.served_windows] == [
                (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 2, tzinfo=UTC))
            ]
            assert insert_count[0] == 0, "serve-stale must not compute inline"
        else:
            assert result.stale is False
            assert stale_job.id not in result.job_ids
            assert insert_count[0] == 1

    def test_stale_while_revalidate_rechecks_coverage_after_overlap_filtering(self):
        query_info, query_hash = self._make_query_info()

        now = django_timezone.now()
        # An older broad stale job fully covers the range, but a newer narrow stale job
        # overlaps it. The overlap filter prefers the newer job and evicts the broad one,
        # reopening gaps (Jan 1–2 and Jan 3–4) — serving that set would silently drop
        # covered days, so the executor must fall through to recompute instead.
        for time_range, created_ago_h in [
            ((datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 4, tzinfo=UTC)), 3),
            ((datetime(2024, 1, 2, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC)), 2),
        ]:
            job = PreaggregationJob.objects.create(
                team=self.team,
                query_hash=query_hash,
                time_range_start=time_range[0],
                time_range_end=time_range[1],
                status=PreaggregationJob.Status.READY,
                expires_at=now - timedelta(hours=1),
            )
            PreaggregationJob.objects.filter(id=job.id).update(created_at=now - timedelta(hours=created_ago_h))

        executor = LazyComputationExecutor(
            ttl_schedule=TtlSchedule.from_seconds(60 * 60), stale_while_revalidate_seconds=6 * 60 * 60
        )
        insert_count = [0]

        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 4, tzinfo=UTC),
            run_insert=lambda t, j: insert_count.__setitem__(0, insert_count[0] + 1),
        )

        assert result.ready is True
        assert result.stale is False, "gappy filtered coverage must not be served as a stale hit"
        assert insert_count[0] > 0

    def test_stale_while_revalidate_must_stay_under_expiry_buffer(self):
        # A grace at/above EXPIRY_BUFFER_SECONDS could return PG jobs whose ClickHouse
        # rows were already TTL-deleted — silent empty reads. Constructor must refuse.
        with self.assertRaises(ValueError):
            LazyComputationExecutor(stale_while_revalidate_seconds=EXPIRY_BUFFER_SECONDS)

    def test_fresh_ready_job_is_reused(self):
        query_info, query_hash = self._make_query_info()

        fresh_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        one_hour = 60 * 60
        executor = LazyComputationExecutor(ttl_schedule=TtlSchedule.from_seconds(one_hour))
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        assert fresh_job.id in result.job_ids
        # Coverage pre-existed, so a quorum-skipping caller may read it in-request.
        assert result.freshly_built is False

    def test_returned_jobs_cover_range_when_overlap_filter_evicts_broad_job(self):
        query_info, query_hash = self._make_query_info()

        now = django_timezone.now()
        # Two fresh READY jobs whose union covers [Jan 1, Jan 9), but the overlap
        # filter drops the older broad one, which leaves [Jan 8, Jan 9) uncovered
        # in the filtered set. The executor must compute that window instead of
        # serving the set with the hole.
        for time_range, created_ago_h in [
            ((datetime(2024, 1, 2, tzinfo=UTC), datetime(2024, 1, 9, tzinfo=UTC)), 2),
            ((datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 8, tzinfo=UTC)), 1),
        ]:
            job = PreaggregationJob.objects.create(
                team=self.team,
                query_hash=query_hash,
                time_range_start=time_range[0],
                time_range_end=time_range[1],
                status=PreaggregationJob.Status.READY,
                expires_at=now + timedelta(days=7),
            )
            PreaggregationJob.objects.filter(id=job.id).update(created_at=now - timedelta(hours=created_ago_h))

        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 9, tzinfo=UTC)
        executor = LazyComputationExecutor()
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=start,
            end=end,
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        returned_jobs = list(PreaggregationJob.objects.filter(id__in=result.job_ids))
        assert find_missing_contiguous_windows(returned_jobs, start, end) == []

    def test_returned_jobs_cover_range_when_a_job_expires_after_the_coverage_check(self) -> None:
        query_info, query_hash = self._make_query_info()
        now = django_timezone.now()
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 3, tzinfo=UTC)
        jobs = [
            PreaggregationJob.objects.create(
                team=self.team,
                query_hash=query_hash,
                time_range_start=start + timedelta(days=day),
                time_range_end=start + timedelta(days=day + 1),
                status=PreaggregationJob.Status.READY,
                expires_at=now + timedelta(days=7),
            )
            for day in range(2)
        ]

        def find_then_expire_one(*args: Any, **kwargs: Any) -> list[PreaggregationJob]:
            found = find_existing_jobs(*args, **kwargs)
            PreaggregationJob.objects.filter(id=jobs[1].id).update(expires_at=now - timedelta(seconds=1))
            return found

        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.find_existing_jobs",
            side_effect=find_then_expire_one,
        ):
            result = LazyComputationExecutor().execute(
                team=self.team, query_info=query_info, start=start, end=end, run_insert=lambda t, j: None
            )

        assert result.ready is True
        returned_jobs = list(PreaggregationJob.objects.filter(id__in=result.job_ids))
        assert find_missing_contiguous_windows(returned_jobs, start, end) == []

    def test_variable_ttl_creates_jobs_with_different_expiry(self):
        query_info, _ = self._make_query_info()

        now = django_timezone.now()
        today_start = datetime(now.year, now.month, now.day, tzinfo=UTC)

        schedule = TtlSchedule(
            rules=[(today_start, 900)],  # today: 15 min
            default_ttl_seconds=86400,  # else: 1 day
        )

        # Query spanning today and 2 days before
        range_start = today_start - timedelta(days=2)
        range_end = today_start + timedelta(days=1)

        executor = LazyComputationExecutor(ttl_schedule=schedule)
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=range_start,
            end=range_end,
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        jobs = list(PreaggregationJob.objects.filter(id__in=result.job_ids).order_by("time_range_start"))
        assert len(jobs) >= 2

        # Older jobs should have longer TTL, today's job should have shorter TTL
        today_jobs = [j for j in jobs if j.time_range_start >= today_start]
        older_jobs = [j for j in jobs if j.time_range_start < today_start]
        assert len(today_jobs) >= 1
        assert len(older_jobs) >= 1

        for j in today_jobs:
            assert j.expires_at is not None
            ttl = (j.expires_at - j.created_at).total_seconds()
            assert ttl < 1000  # ~15 min

        for j in older_jobs:
            assert j.expires_at is not None
            ttl = (j.expires_at - j.created_at).total_seconds()
            assert ttl > 80000  # ~1 day

    def test_jittered_jobs_survive_past_the_base_ttl(self):
        # If the freshness check used the base TTL while creation used the jittered one,
        # this job would be judged stale before its expiry and recomputed on every read.
        query_info, _ = self._make_query_info()
        schedule = TtlSchedule(rules=[], default_ttl_seconds=3600, default_ttl_jitter_seconds=14 * 24 * 60 * 60)
        executor = LazyComputationExecutor(ttl_schedule=schedule)

        with time_machine.travel("2026-01-15T12:00:00Z", tick=False) as frozen:
            start = datetime(2026, 1, 5, tzinfo=UTC)
            end = datetime(2026, 1, 6, tzinfo=UTC)
            result = executor.execute(
                team=self.team, query_info=query_info, start=start, end=end, run_insert=lambda t, j: None
            )
            assert result.ready is True
            [job] = PreaggregationJob.objects.filter(id__in=result.job_ids)
            assert job.expires_at is not None
            jittered_ttl = (job.expires_at - job.created_at).total_seconds()
            # This window's deterministic offset is nonzero, so the job outlives the base TTL
            assert jittered_ttl > 3600

            frozen.shift(timedelta(seconds=(3600 + jittered_ttl) / 2))
            result = executor.execute(
                team=self.team, query_info=query_info, start=start, end=end, run_insert=lambda t, j: None
            )
            assert result.ready is True
            assert result.job_ids == [job.id]
            assert PreaggregationJob.objects.count() == 1

    def test_timezone_aware_ttl_creates_jobs_with_correct_expiry(self):
        query_info, _ = self._make_query_info()

        self.team.timezone = "Pacific/Tongatapu"
        self.team.save()

        schedule = parse_ttl_schedule(
            {"0d": 60, "7d": 3600, "default": 86400},
            team_timezone="Pacific/Tongatapu",
        )

        now = django_timezone.now()
        today_utc = datetime(now.year, now.month, now.day, tzinfo=UTC)

        executor = LazyComputationExecutor(ttl_schedule=schedule)
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=today_utc - timedelta(days=10),
            end=today_utc + timedelta(days=1),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        jobs = list(PreaggregationJob.objects.filter(id__in=result.job_ids))
        assert len(jobs) >= 2

        for job in jobs:
            assert job.expires_at is not None
            expected_ttl = schedule.get_ttl(job.time_range_start)
            actual_ttl = (job.expires_at - job.created_at).total_seconds()
            assert abs(actual_ttl - expected_ttl) < 10, (
                f"Job {job.time_range_start}: expected TTL ~{expected_ttl}, got {actual_ttl}"
            )

    # --- Stale + race condition ---

    def test_stale_per_schedule_with_concurrent_replacement(self):
        query_info, query_hash = self._make_query_info()

        # A READY job exists but is stale per a 1-hour schedule (created 2 hours ago).
        # Its PG expires_at is still valid — the staleness is schedule-level only.
        stale_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
            expires_at=django_timezone.now() + timedelta(days=5),
        )
        PreaggregationJob.objects.filter(id=stale_job.id).update(
            created_at=django_timezone.now() - timedelta(hours=2),
        )

        one_hour = 60 * 60
        executor = LazyComputationExecutor(
            ttl_schedule=TtlSchedule.from_seconds(one_hour),
            wait_timeout_seconds=5.0,
            poll_interval_seconds=0.05,
        )

        # Simulate: our create loses the race (another executor got there first),
        # then on the next loop we find their PENDING job, then it completes.
        other_pending = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(hours=1),
        )

        def mock_wait(pubsub, duration):
            other_pending.status = PreaggregationJob.Status.READY
            other_pending.computed_at = django_timezone.now()
            other_pending.save()
            return {"type": b"message", "data": b"ready"}

        with patch.object(executor, "_wait_for_notification", side_effect=mock_wait):
            result = executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 2, tzinfo=UTC),
                run_insert=lambda t, j: None,
            )

        assert result.ready is True
        # The stale job was filtered out, the other executor's job was used
        assert stale_job.id not in result.job_ids
        assert other_pending.id in result.job_ids

    # --- Waiting for pending jobs ---

    def test_waits_for_pending_job_then_succeeds(self):
        query_info, query_hash = self._make_query_info()

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        def mock_wait(pubsub, duration):
            pending_job.status = PreaggregationJob.Status.READY
            pending_job.computed_at = django_timezone.now()
            pending_job.save()
            return {"type": b"message", "channel": job_channel(pending_job.id).encode(), "data": b"ready"}

        executor = LazyComputationExecutor(wait_timeout_seconds=5.0, poll_interval_seconds=0.1)
        with patch.object(executor, "_wait_for_notification", side_effect=mock_wait):
            result = executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 2, tzinfo=UTC),
                run_insert=lambda t, j: None,
            )

        assert result.ready is True
        assert pending_job.id in result.job_ids

    def test_timeout_when_job_stays_pending(self):
        query_info, query_hash = self._make_query_info()

        PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        executor = LazyComputationExecutor(wait_timeout_seconds=0.3, poll_interval_seconds=0.1)
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is False
        assert result.wait_timed_out
        assert any("Timeout" in e for e in result.errors)

    def test_does_not_create_duplicate_for_pending_range(self):
        query_info, query_hash = self._make_query_info()

        PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        executor = LazyComputationExecutor(wait_timeout_seconds=0.3, poll_interval_seconds=0.1)
        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.create_lazy_computation_job",
            wraps=create_lazy_computation_job,
        ) as mock_create:
            executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 2, tzinfo=UTC),
                run_insert=lambda t, j: None,
            )

        mock_create.assert_not_called()

    # --- Insert-first ordering ---

    def test_inserts_missing_ranges_before_waiting_for_pending(self):
        query_info, query_hash = self._make_query_info()

        # Jan 1 is PENDING (another executor), Jan 2 is missing
        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        insert_times: list[float] = []
        wait_times: list[float] = []

        def mock_insert(team, job):
            insert_times.append(time_mod.monotonic())

        def mock_wait(pubsub, duration):
            wait_times.append(time_mod.monotonic())
            # Simulate the pending job completing
            pending_job.status = PreaggregationJob.Status.READY
            pending_job.computed_at = django_timezone.now()
            pending_job.save()
            return {"type": b"message", "data": b"ready"}

        executor = LazyComputationExecutor(wait_timeout_seconds=5.0, poll_interval_seconds=0.1)
        with patch.object(executor, "_wait_for_notification", side_effect=mock_wait):
            result = executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 3, tzinfo=UTC),
                run_insert=mock_insert,
            )

        assert result.ready is True
        assert len(result.job_ids) == 2
        # Insert happened before waiting
        assert len(insert_times) == 1
        assert len(wait_times) >= 1
        assert insert_times[0] < wait_times[0]

    # --- Retry behavior ---

    def test_retries_on_retryable_error_then_succeeds(self):
        query_info, query_hash = self._make_query_info()
        insert_count = [0]

        def mock_insert(team, job):
            insert_count[0] += 1
            if insert_count[0] == 1:
                raise ConnectionError("Connection refused")

        executor = LazyComputationExecutor(max_retries=2)
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=mock_insert,
        )

        assert result.ready is True
        assert insert_count[0] == 2

    def test_gives_up_after_max_retries(self):
        query_info, query_hash = self._make_query_info()
        insert_count = [0]

        def always_fail(team, job):
            insert_count[0] += 1
            raise ConnectionError("Connection refused")

        executor = LazyComputationExecutor(max_retries=2, wait_timeout_seconds=5.0)
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=always_fail,
        )

        assert result.ready is False
        # 1 initial attempt + 2 retries = 3
        assert insert_count[0] == 3
        assert any("Max retries" in e for e in result.errors)

    # --- Non-retryable errors ---

    def test_non_retryable_error_exits_immediately(self):
        query_info, query_hash = self._make_query_info()
        insert_count = [0]

        def syntax_error(team, job):
            insert_count[0] += 1
            raise ServerException(message="Syntax error", code=62)

        executor = LazyComputationExecutor(max_retries=3)
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 3, tzinfo=UTC),
            run_insert=syntax_error,
        )

        assert result.ready is False
        assert insert_count[0] == 1
        assert len(result.errors) == 1
        assert result.job_ids == []

    def test_cancelled_activity_propagates_and_fails_the_job(self):
        query_info, query_hash = self._make_query_info()
        insert_count = [0]

        def cancelled(team, job):
            insert_count[0] += 1
            raise CancelledError("Cancelled")

        executor = LazyComputationExecutor(max_retries=3)
        with pytest.raises(CancelledError):
            executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 2, tzinfo=UTC),
                run_insert=cancelled,
            )

        assert insert_count[0] == 1
        assert list(PreaggregationJob.objects.filter(query_hash=query_hash).values_list("status", flat=True)) == [
            PreaggregationJob.Status.FAILED
        ]

    def test_non_retryable_error_does_not_block_future_queries(self):
        query_info, query_hash = self._make_query_info()

        executor = LazyComputationExecutor(max_retries=3)

        # First call fails with non-retryable error
        result1 = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: (_ for _ in ()).throw(ServerException(message="Syntax error", code=62)),
        )
        assert result1.ready is False

        # Second call succeeds — failed job is ignored, new job is created
        result2 = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )
        assert result2.ready is True
        assert len(result2.job_ids) == 1

    # --- Stale job recovery ---

    def test_stale_pending_job_gets_replaced(self):
        query_info, query_hash = self._make_query_info()

        stale_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        PreaggregationJob.objects.filter(id=stale_job.id).update(
            created_at=django_timezone.now() - timedelta(seconds=120),
        )

        executor = LazyComputationExecutor(
            stale_pending_threshold_seconds=0.1,
            ch_start_grace_period_seconds=0.1,
            wait_timeout_seconds=5.0,
            poll_interval_seconds=0.05,
        )
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        assert len(result.job_ids) == 1
        # Original stale job should be FAILED, a new job was created
        stale_job.refresh_from_db()
        assert stale_job.status == PreaggregationJob.Status.FAILED
        assert result.job_ids[0] != stale_job.id

    def test_non_stale_pending_job_is_not_marked_failed(self):
        query_info, query_hash = self._make_query_info()

        PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        executor = LazyComputationExecutor(
            stale_pending_threshold_seconds=300,
            ch_start_grace_period_seconds=300,
            wait_timeout_seconds=0.3,
            poll_interval_seconds=0.1,
        )
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        # Times out, but job is NOT marked as stale/failed
        assert result.ready is False
        pending_jobs = PreaggregationJob.objects.filter(
            team=self.team, query_hash=query_hash, status=PreaggregationJob.Status.PENDING
        )
        assert pending_jobs.count() == 1

    # --- Exponential backoff ---

    def test_exponential_backoff_increases_poll_interval(self):
        query_info, query_hash = self._make_query_info()

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        wait_durations: list[float] = []

        def mock_wait(pubsub, duration):
            wait_durations.append(duration)
            if len(wait_durations) == 5:
                pending_job.status = PreaggregationJob.Status.READY
                pending_job.computed_at = django_timezone.now()
                pending_job.save()
                return {"type": b"message", "data": b"ready"}
            return None

        executor = LazyComputationExecutor(
            wait_timeout_seconds=100.0,
            poll_interval_seconds=0.5,
            max_poll_interval_seconds=4.0,
        )
        with patch.object(executor, "_wait_for_notification", side_effect=mock_wait):
            result = executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 2, tzinfo=UTC),
                run_insert=lambda t, j: None,
            )

        assert result.ready is True
        assert len(wait_durations) == 5
        assert wait_durations[0] == pytest.approx(0.5, abs=0.01)
        assert wait_durations[1] == pytest.approx(1.0, abs=0.01)
        assert wait_durations[2] == pytest.approx(2.0, abs=0.01)
        assert wait_durations[3] == pytest.approx(4.0, abs=0.01)
        assert wait_durations[4] == pytest.approx(4.0, abs=0.01)

    def test_backoff_resets_after_successful_insert(self):
        query_info, query_hash = self._make_query_info()

        # Jan 1 is PENDING, Jan 2 is missing
        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        wait_durations: list[float] = []

        def mock_wait(pubsub, duration):
            wait_durations.append(duration)
            if len(wait_durations) == 2:
                pending_job.status = PreaggregationJob.Status.READY
                pending_job.computed_at = django_timezone.now()
                pending_job.save()
                return {"type": b"message", "data": b"ready"}
            return None

        executor = LazyComputationExecutor(
            wait_timeout_seconds=100.0,
            poll_interval_seconds=1.0,
            max_poll_interval_seconds=8.0,
        )
        with patch.object(executor, "_wait_for_notification", side_effect=mock_wait):
            result = executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 3, tzinfo=UTC),
                run_insert=lambda t, j: None,
            )

        assert result.ready is True
        # Sequence: insert Jan 2 (reset backoff) → loop back → find Jan 1 PENDING
        # → wait(1.0) → wait(2.0) → Jan 1 ready → done
        # The first wait is 1.0 (reset from insert), not a higher value
        assert len(wait_durations) == 2
        assert wait_durations[0] == pytest.approx(1.0, abs=0.01)
        assert wait_durations[1] == pytest.approx(2.0, abs=0.01)


class TestPubsubAndStaleDetection(BaseTest):
    # --- Stale detection with CH liveness ---

    def test_stale_detection_ch_not_started_within_grace(self):
        executor = LazyComputationExecutor(
            stale_pending_threshold_seconds=0.1,
            ch_start_grace_period_seconds=300,
        )

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        pending_job.refresh_from_db()

        assert executor._is_job_stale(pending_job) is False

    def test_stale_detection_ch_not_started_past_grace(self):
        executor = LazyComputationExecutor(
            stale_pending_threshold_seconds=0.1,
            ch_start_grace_period_seconds=1,
        )

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        PreaggregationJob.objects.filter(id=pending_job.id).update(
            created_at=django_timezone.now() - timedelta(seconds=10),
        )
        pending_job.refresh_from_db()

        assert executor._is_job_stale(pending_job) is True

    def test_stale_detection_ch_started_still_running(self):
        executor = LazyComputationExecutor(stale_pending_threshold_seconds=0.1)

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        pending_job.refresh_from_db()

        set_ch_query_started(pending_job.id)

        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.is_ch_query_alive",
            return_value=True,
        ):
            assert executor._is_job_stale(pending_job) is False

    def test_stale_detection_ch_started_not_running(self):
        executor = LazyComputationExecutor(stale_pending_threshold_seconds=0.1)

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        PreaggregationJob.objects.filter(id=pending_job.id).update(
            created_at=django_timezone.now() - timedelta(seconds=10),
        )
        pending_job.refresh_from_db()

        set_ch_query_started(pending_job.id)

        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.is_ch_query_alive",
            return_value=False,
        ):
            assert executor._is_job_stale(pending_job) is True

    def test_marks_stale_pending_job_as_failed(self):
        executor = LazyComputationExecutor(stale_pending_threshold_seconds=0.1)

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        result = executor._try_mark_stale_job_as_failed(pending_job)

        assert result is True
        pending_job.refresh_from_db()
        assert pending_job.status == PreaggregationJob.Status.FAILED
        assert pending_job.error is not None and "stale" in pending_job.error.lower()

    def test_only_one_waiter_marks_stale_job(self):
        executor = LazyComputationExecutor(stale_pending_threshold_seconds=0.1)

        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

        result1 = executor._try_mark_stale_job_as_failed(pending_job)
        assert result1 is True

        result2 = executor._try_mark_stale_job_as_failed(pending_job)
        assert result2 is False

    # --- Publish on terminal transitions ---

    def test_publish_on_successful_insert(self):
        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.publish_job_completion"
        ) as mock_publish:
            query = parse_select(
                "SELECT toStartOfDay(timestamp) as a, [] as b, uniqExactState(person_id) as c FROM events GROUP BY a"
            )
            assert isinstance(query, ast.SelectQuery)
            query_info = LazyComputationQuery(
                query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
            )

            executor = LazyComputationExecutor()
            result = executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 1, 1, tzinfo=UTC),
                end=datetime(2024, 1, 2, tzinfo=UTC),
                run_insert=lambda t, j: None,
            )
            assert result.ready is True
            assert mock_publish.call_count == 1
            assert mock_publish.call_args[0][1] == "ready"

    def test_publish_on_failed_insert(self):
        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.publish_job_completion"
        ) as mock_publish:
            query = parse_select(
                "SELECT toStartOfDay(timestamp) as a, [] as b, uniqExactState(person_id) as c FROM events GROUP BY a"
            )
            assert isinstance(query, ast.SelectQuery)
            query_info = LazyComputationQuery(
                query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
            )

            executor = LazyComputationExecutor(max_retries=0)
            result = executor.execute(
                team=self.team,
                query_info=query_info,
                start=datetime(2024, 2, 1, tzinfo=UTC),
                end=datetime(2024, 2, 2, tzinfo=UTC),
                run_insert=lambda t, j: (_ for _ in ()).throw(Exception("boom")),
            )
            assert result.ready is False
            assert mock_publish.call_count == 1
            assert mock_publish.call_args[0][1] == "failed"

    def test_publish_on_stale_mark(self):
        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.publish_job_completion"
        ) as mock_publish:
            executor = LazyComputationExecutor()
            stale_job = PreaggregationJob.objects.create(
                team=self.team,
                query_hash="stale_hash",
                time_range_start=datetime(2024, 3, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 3, 2, tzinfo=UTC),
                status=PreaggregationJob.Status.PENDING,
                expires_at=django_timezone.now() + timedelta(days=7),
            )
            executor._try_mark_stale_job_as_failed(stale_job)
            assert mock_publish.call_count == 1
            assert mock_publish.call_args[0][1] == "failed"


class _FakeMonotonicClock:
    """Stand-in for the executor's `time` module. The clock moves only when the
    executor sleeps, so a wait deadline arrives after a fixed number of loop
    passes and costs no wall-clock time. Each reading also adds a small tick, so
    a loop that stops pacing still reaches the deadline instead of spinning
    forever."""

    TICK_SECONDS = 0.001

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        reading = self.now
        self.now += self.TICK_SECONDS
        return reading

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class TestJobLifecycleCounters(BaseTest):
    """Counters that answer "how many jobs were we creating vs finishing" — the
    framework runs jobs synchronously, so PENDING is just "INSERT in flight" and
    a periodic gauge sample misses everything that started and finished between
    scrapes. These counters fire at the exact PG transitions so
    `rate(created) - rate(finished)` reflects real throughput."""

    TABLE = LazyComputationTable.PREAGGREGATION_RESULTS

    def _query_info(self) -> LazyComputationQuery:
        query = parse_select(
            "SELECT toStartOfDay(timestamp) as a, [] as b, uniqExactState(person_id) as c FROM events GROUP BY a"
        )
        assert isinstance(query, ast.SelectQuery)
        return LazyComputationQuery(query=query, table=self.TABLE, timezone="UTC")

    @staticmethod
    def _delta(metric, labels: dict[str, str], before: float) -> float:
        sample = metric.labels(**labels)._value.get()
        return sample - before

    def test_full_miss_increments_created_miss_and_finished_ready(self):
        """A fresh range with no pre-existing READY data is a full miss — the
        single job created here must land on the `cache_state="miss"` series so
        miss-execution / miss-job rates can be cross-divided downstream."""
        from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
            LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
            LAZY_COMPUTATION_JOBS_FINISHED_TOTAL,
        )

        miss_before = LAZY_COMPUTATION_JOBS_CREATED_TOTAL.labels(cache_state="miss", table=str(self.TABLE))._value.get()
        ready_before = LAZY_COMPUTATION_JOBS_FINISHED_TOTAL.labels(outcome="ready", table=str(self.TABLE))._value.get()

        executor = LazyComputationExecutor()
        result = executor.execute(
            team=self.team,
            query_info=self._query_info(),
            start=datetime(2024, 4, 1, tzinfo=UTC),
            end=datetime(2024, 4, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        assert (
            self._delta(
                LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
                {"cache_state": "miss", "table": str(self.TABLE)},
                miss_before,
            )
            == 1.0
        )
        assert (
            self._delta(
                LAZY_COMPUTATION_JOBS_FINISHED_TOTAL,
                {"outcome": "ready", "table": str(self.TABLE)},
                ready_before,
            )
            == 1.0
        )

    def test_partial_hit_increments_created_partial_hit(self):
        """When the requested range partially overlaps a pre-existing READY job,
        the executor only creates the missing-window job — and that job belongs
        to the `partial_hit` series, not `miss`. This is how downstream tells
        "we are recomputing 1 day on top of 6 cached" apart from "fresh 7-day
        miss"."""
        from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
            LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
        )

        query_info = self._query_info()
        query_hash = compute_query_hash(query_info)

        # Seed a READY job covering Jan 1 only; request Jan 1–3, forcing the
        # executor to create exactly one new job (Jan 2–3) with prior coverage
        # already present.
        PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 8, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 8, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.READY,
            expires_at=django_timezone.now() + timedelta(days=7),
            computed_at=django_timezone.now(),
        )

        miss_before = LAZY_COMPUTATION_JOBS_CREATED_TOTAL.labels(cache_state="miss", table=str(self.TABLE))._value.get()
        partial_before = LAZY_COMPUTATION_JOBS_CREATED_TOTAL.labels(
            cache_state="partial_hit", table=str(self.TABLE)
        )._value.get()

        executor = LazyComputationExecutor()
        result = executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 8, 1, tzinfo=UTC),
            end=datetime(2024, 8, 3, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert result.ready is True
        assert (
            self._delta(
                LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
                {"cache_state": "partial_hit", "table": str(self.TABLE)},
                partial_before,
            )
            == 1.0
        )
        # And critically: the miss series did NOT move — a partial hit must not
        # contaminate the miss-execution / miss-job ratio.
        assert (
            self._delta(
                LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
                {"cache_state": "miss", "table": str(self.TABLE)},
                miss_before,
            )
            == 0.0
        )

    def test_failed_insert_increments_created_and_finished_failed(self):
        from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
            LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
            LAZY_COMPUTATION_JOBS_FINISHED_TOTAL,
        )

        miss_before = LAZY_COMPUTATION_JOBS_CREATED_TOTAL.labels(cache_state="miss", table=str(self.TABLE))._value.get()
        failed_before = LAZY_COMPUTATION_JOBS_FINISHED_TOTAL.labels(
            outcome="failed", table=str(self.TABLE)
        )._value.get()

        executor = LazyComputationExecutor(max_retries=0)
        result = executor.execute(
            team=self.team,
            query_info=self._query_info(),
            start=datetime(2024, 5, 1, tzinfo=UTC),
            end=datetime(2024, 5, 2, tzinfo=UTC),
            run_insert=lambda t, j: (_ for _ in ()).throw(Exception("boom")),
        )

        assert result.ready is False
        assert (
            self._delta(
                LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
                {"cache_state": "miss", "table": str(self.TABLE)},
                miss_before,
            )
            == 1.0
        )
        assert (
            self._delta(
                LAZY_COMPUTATION_JOBS_FINISHED_TOTAL,
                {"outcome": "failed", "table": str(self.TABLE)},
                failed_before,
            )
            == 1.0
        )

    def test_lost_create_race_increments_conflicts_not_created(self):
        """Two executors racing on the same range produce one row in PG, not two:
        the loser must count a conflict, never a create."""
        from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
            LAZY_COMPUTATION_JOB_CREATE_CONFLICTS_TOTAL,
            LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
        )

        miss_before = LAZY_COMPUTATION_JOBS_CREATED_TOTAL.labels(cache_state="miss", table=str(self.TABLE))._value.get()
        conflicts_before = LAZY_COMPUTATION_JOB_CREATE_CONFLICTS_TOTAL.labels(table=str(self.TABLE))._value.get()

        # Range has no existing coverage, so the executor enters the create path
        # on every loop iteration. Patching `create_lazy_computation_job` to
        # always return None simulates losing the partial-unique-index race on
        # every attempt; the executor times out shortly after. The fake clock
        # advances on the executor's own sleeps, so the timeout arrives after a
        # fixed number of passes rather than after 0.2s of contended CPU.
        clock = _FakeMonotonicClock()
        with (
            patch(
                "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.create_lazy_computation_job",
                return_value=None,
            ),
            patch("products.analytics_platform.backend.lazy_computation.lazy_computation_executor.time", clock),
        ):
            executor = LazyComputationExecutor(wait_timeout_seconds=0.2, poll_interval_seconds=0.05)
            result = executor.execute(
                team=self.team,
                query_info=self._query_info(),
                start=datetime(2024, 6, 1, tzinfo=UTC),
                end=datetime(2024, 6, 2, tzinfo=UTC),
                run_insert=lambda t, j: None,
            )
            assert result.ready is False  # Timed out: every create attempt lost the race.
        # Repeated conflicts on a still-missing window must pace instead of
        # hot-spinning no-op inserts, and the pacing must stay inside the wait
        # budget instead of extending it.
        assert len(clock.sleeps) >= 1
        assert sum(clock.sleeps) <= 0.2

        assert (
            self._delta(
                LAZY_COMPUTATION_JOBS_CREATED_TOTAL,
                {"cache_state": "miss", "table": str(self.TABLE)},
                miss_before,
            )
            == 0.0
        )
        assert (
            self._delta(
                LAZY_COMPUTATION_JOB_CREATE_CONFLICTS_TOTAL,
                {"table": str(self.TABLE)},
                conflicts_before,
            )
            > 0
        )

    def test_stale_mark_increments_finished_stale(self):
        """When execute() finds a PENDING job whose owner has crashed, the
        winning waiter both flips the row to FAILED and bumps
        `finished{stale}`. Losing waiters take the same branch and see
        `marked=False`, so no double-count is possible."""
        from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
            LAZY_COMPUTATION_JOBS_FINISHED_TOTAL,
        )

        # Seed a PENDING job older than the executor's CH-start grace period,
        # with no Redis heartbeat: _is_job_stale returns True on the first pass.
        query_info = self._query_info()
        query_hash = compute_query_hash(query_info)
        pending_job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=query_hash,
            time_range_start=datetime(2024, 7, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 7, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        PreaggregationJob.objects.filter(id=pending_job.id).update(
            created_at=django_timezone.now() - timedelta(seconds=10),
        )

        stale_before = LAZY_COMPUTATION_JOBS_FINISHED_TOTAL.labels(outcome="stale", table=str(self.TABLE))._value.get()

        executor = LazyComputationExecutor(
            wait_timeout_seconds=0.5,
            poll_interval_seconds=0.05,
            ch_start_grace_period_seconds=1,
            max_retries=0,
        )
        executor.execute(
            team=self.team,
            query_info=query_info,
            start=datetime(2024, 7, 1, tzinfo=UTC),
            end=datetime(2024, 7, 2, tzinfo=UTC),
            run_insert=lambda t, j: None,
        )

        assert (
            self._delta(
                LAZY_COMPUTATION_JOBS_FINISHED_TOTAL,
                {"outcome": "stale", "table": str(self.TABLE)},
                stale_before,
            )
            == 1.0
        )


class TestIsNonRetryableError(BaseTest):
    @parameterized.expand(
        [
            ("connection_error", ConnectionError("Connection refused")),
            ("os_error", OSError("Network is unreachable")),
            ("timeout_error", TimeoutError("Connection timed out")),
        ]
    )
    def test_network_errors_are_retryable(self, name, error):
        assert is_non_retryable_error(error) is False

    @parameterized.expand(
        [
            ("syntax_error", 62, "Syntax error in SQL"),
            ("illegal_type_of_argument", 43, "Illegal type of argument"),
            ("type_mismatch", 53, "Type mismatch"),
            ("unknown_function", 46, "Unknown function"),
            ("unknown_identifier", 47, "Unknown identifier"),
            ("unknown_table", 60, "Unknown table"),
            ("no_such_column", 16, "No such column"),
            ("timeout", 159, "Timeout exceeded"),
            ("too_many_queries", 202, "Too many simultaneous queries"),
            # The read cap is deterministic for a given window: a retry re-scans
            # the same data only to fail the same way.
            ("too_many_rows_or_bytes", 307, "Limit for rows or bytes to read exceeded"),
            # An OOM won't succeed on an immediate retry — retrying just re-pressures the
            # cluster. Fail fast so the caller can react (e.g. cap the team's window).
            ("memory_limit", 241, "Memory limit exceeded"),
        ]
    )
    def test_clickhouse_non_retryable_error_codes(self, name, code, message):
        error = ServerException(message=message, code=code)
        assert is_non_retryable_error(error) is True
        assert code in NON_RETRYABLE_CLICKHOUSE_ERROR_CODES

    @parameterized.expand(
        [
            ("network_error", 210, "Network error"),
        ]
    )
    def test_clickhouse_retryable_error_codes(self, name, code, message):
        error = ServerException(message=message, code=code)
        assert is_non_retryable_error(error) is False

    def test_wrapped_non_retryable_error_detected(self):
        inner_error = ServerException(message="Syntax error", code=62)
        outer_error = RuntimeError("Query failed")
        outer_error.__cause__ = inner_error

        assert is_non_retryable_error(outer_error) is True

    def test_generic_exception_is_retryable(self):
        error = Exception("Something went wrong")
        assert is_non_retryable_error(error) is False


_INSERT_LOAD_BALANCING_CASES = [
    (LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED, "in_order"),
    (LazyComputationTable.EXPERIMENT_METRIC_EVENTS_PREAGGREGATED, None),
    (LazyComputationTable.PREAGGREGATION_RESULTS, "in_order"),
    (LazyComputationTable.MARKETING_TOUCHPOINTS_PREAGGREGATED, "in_order"),
    (LazyComputationTable.MARKETING_CONVERSIONS_PREAGGREGATED, "in_order"),
    (LazyComputationTable.MARKETING_COSTS_PREAGGREGATED, "in_order"),
    (LazyComputationTable.WEB_OVERVIEW_PREAGGREGATED, "in_order"),
    (LazyComputationTable.WEB_STATS_PREAGGREGATED, "in_order"),
    (LazyComputationTable.WEB_STATS_PATHS_PREAGGREGATED, "in_order"),
    (LazyComputationTable.WEB_VITALS_PATHS_PREAGGREGATED, "in_order"),
    (LazyComputationTable.WEB_STATS_FRUSTRATION_PREAGGREGATED, "in_order"),
    (LazyComputationTable.WEB_GOALS_PREAGGREGATED, "in_order"),
    (LazyComputationTable.SERIES_VALUES_PREAGGREGATED, "in_order"),
    (LazyComputationTable.WEB_SESSIONS_DIMENSIONAL_PREAGGREGATED, "in_order"),
    (LazyComputationTable.WEB_STATS_DIMENSIONAL_PREAGGREGATED, None),
    (LazyComputationTable.WEB_BOUNCES_DIMENSIONAL_PREAGGREGATED, None),
]


class TestInsertSettings(BaseTest):
    def test_insert_settings_guarantee_read_your_writes(self):
        settings = _get_insert_settings(self.team.pk, LazyComputationTable.PREAGGREGATION_RESULTS)

        # The executor marks jobs READY the moment the INSERT returns, which is only sound if
        # the distributed write is synchronous. Production profiles default to async, so this
        # must be set per-query — a missing value here means readers race the distribution queue.
        assert settings["insert_distributed_sync"] == 1
        assert settings["insert_quorum"] == PREAGGREGATION_INSERT_QUORUM
        # Quorum breakage (dead replica, stale ZK registration) must fail fast and fall back,
        # not hold the request for ClickHouse's 600s default quorum wait.
        assert settings["insert_quorum_timeout"] == PREAGGREGATION_INSERT_QUORUM_TIMEOUT_MS
        assert settings["max_execution_time"] == HOGQL_INCREASED_MAX_EXECUTION_TIME
        assert "readonly" not in settings

    def test_background_builder_skips_replica_quorum(self):
        # TEST/DEBUG already force the quorum constant to 0, so pin the production
        # value to make the branch observable: without it a downed or
        # stale-registered replica fails every background build with
        # TOO_FEW_LIVE_REPLICAS until the cluster is repaired.
        with patch(
            f"products.analytics_platform.backend.lazy_computation.lazy_computation_executor.PREAGGREGATION_INSERT_QUORUM",
            "auto",
        ):
            table = LazyComputationTable.PREAGGREGATION_RESULTS
            assert _get_insert_settings(self.team.pk, table)["insert_quorum"] == "auto"
            assert _get_insert_settings(self.team.pk, table, read_after_write=False)["insert_quorum"] == 0

    def test_insert_settings_carry_the_native_read_settings_for_a_switched_team(self):
        table = LazyComputationTable.PREAGGREGATION_RESULTS
        if not CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            assert "json_type_escape_dots_in_keys" not in _get_insert_settings(self.team.pk, table)
        with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", str(self.team.pk)):
            switched = _get_insert_settings(self.team.pk, table)
        assert switched["json_type_escape_dots_in_keys"] == 1
        assert switched["output_format_json_escape_forward_slashes"] == 0
        # The INSERT's SELECT is printed with the job's modifiers, so a per-query switch wins over the team's.
        forced_on = _get_insert_settings(self.team.pk, table, modifiers=HogQLQueryModifiers(useNewEventsSchema=True))
        assert forced_on["json_type_escape_dots_in_keys"] == 1
        with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", str(self.team.pk)):
            forced_off = _get_insert_settings(
                self.team.pk, table, modifiers=HogQLQueryModifiers(useNewEventsSchema=False)
            )
        assert "json_type_escape_dots_in_keys" not in forced_off

    @parameterized.expand(_INSERT_LOAD_BALANCING_CASES)
    def test_insert_load_balancing_follows_the_read_table(self, table, expected_load_balancing):
        assert _get_insert_settings(self.team.pk, table).get("load_balancing") == expected_load_balancing

    def test_insert_load_balancing_cases_cover_every_table(self):
        assert {table for table, _ in _INSERT_LOAD_BALANCING_CASES} == set(LazyComputationTable)


class TestInsertSettingsAppliedToInserts(BaseTest):
    INSERT_QUERY = """
        SELECT
            toStartOfDay(timestamp) as time_window_start,
            [] as breakdown_value,
            uniqExactState(person_id) as uniq_exact_state
        FROM events
        WHERE event = '$pageview'
            AND timestamp >= {time_window_min}
            AND timestamp < {time_window_max}
        GROUP BY time_window_start
    """

    @parameterized.expand(
        [
            ("default_read_after_write", {}, "auto", {}),
            ("background_no_quorum", {"read_after_write": False}, 0, {}),
            # Caller overrides must win over the defaults and over spill_to_disk's threshold.
            (
                "caller_settings_override_defaults",
                {
                    "spill_to_disk": True,
                    "insert_settings": {"max_memory_usage": 7, "max_bytes_before_external_group_by": 3},
                },
                "auto",
                {"max_memory_usage": 7, "max_bytes_before_external_group_by": 3},
            ),
            # The modifiers switch the SELECT's events table, and the read settings must follow it, not the team.
            (
                "modifier_switches_events_table",
                {"modifiers": HogQLQueryModifiers(useNewEventsSchema=not CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA)},
                "auto",
                events_read_settings(not CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA),
            ),
        ]
    )
    def test_manual_insert_path_passes_insert_settings_to_clickhouse(
        self, _name, extra_kwargs, expected_quorum, expected_overrides
    ):
        # The quorum constant is patched to its production value because TEST forces
        # it to 0, which would make both parameter rows assert the same settings.
        with (
            patch(
                f"products.analytics_platform.backend.lazy_computation.lazy_computation_executor.PREAGGREGATION_INSERT_QUORUM",
                "auto",
            ),
            patch(
                f"products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute"
            ) as mock_execute,
        ):
            result = ensure_precomputed(
                team=self.team,
                insert_query=self.INSERT_QUERY,
                time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                **extra_kwargs,
            )
            expected_settings = _get_insert_settings(
                self.team.pk,
                LazyComputationTable.PREAGGREGATION_RESULTS,
                spill_to_disk=extra_kwargs.get("spill_to_disk", False),
                read_after_write=extra_kwargs.get("read_after_write", True),
                overrides=extra_kwargs.get("insert_settings"),
                modifiers=extra_kwargs.get("modifiers"),
            )

        assert result.ready is True
        # Bind the assertion to the INSERT specifically, so the test doesn't break (or silently
        # check the wrong call) if the executor flow ever issues other queries around the insert.
        insert_calls = [c for c in mock_execute.call_args_list if c.args[0].lstrip().startswith("INSERT")]
        assert len(insert_calls) == 1  # one missing range -> one INSERT
        assert insert_calls[0].kwargs["settings"] == expected_settings
        assert insert_calls[0].kwargs["settings"]["insert_quorum"] == expected_quorum
        assert insert_calls[0].kwargs["settings"].items() >= expected_overrides.items()
        # The coverage landed in this call, so quorum-skipping callers must not read it yet.
        assert result.freshly_built is True

    def test_an_insert_gets_only_the_time_left_until_the_deadline(self):
        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute"
        ) as mock_execute:
            ensure_precomputed(
                team=self.team,
                insert_query=self.INSERT_QUERY,
                time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                insert_deadline=time_mod.monotonic() + 30,
            )

        [insert_call] = [c for c in mock_execute.call_args_list if c.args[0].lstrip().startswith("INSERT")]
        assert 1 <= insert_call.kwargs["settings"]["max_execution_time"] <= 30

    @parameterized.expand(
        [
            ("quorum_skipped_waits_for_replication", {"read_after_write": False}, True),
            ("quorum_insert_needs_no_wait", {}, False),
        ]
    )
    def test_settle_wait_after_quorumless_build(self, _name, extra_kwargs, expect_sleep):
        # Without the wait, the builder's immediate read-back can land on a replica the
        # quorum-less parts have not reached and cache a partial result for the TTL.
        with (
            patch(
                f"products.analytics_platform.backend.lazy_computation.lazy_computation_executor.PREAGGREGATION_REPLICATION_SETTLE_SECONDS",
                1.0,
            ),
            patch(
                f"products.analytics_platform.backend.lazy_computation.lazy_computation_executor.time.sleep"
            ) as mock_sleep,
            patch(f"products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute"),
        ):
            result = ensure_precomputed(
                team=self.team,
                insert_query=self.INSERT_QUERY,
                time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                **extra_kwargs,
            )

        assert result.ready is True
        assert result.freshly_built is True
        if expect_sleep:
            mock_sleep.assert_called_once_with(1.0)
        else:
            mock_sleep.assert_not_called()

    def test_ast_insert_path_passes_insert_settings_to_clickhouse(self):
        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        query = parse_select(
            self.INSERT_QUERY,
            placeholders={
                "time_window_min": ast.Constant(value=datetime(2024, 1, 1, tzinfo=UTC)),
                "time_window_max": ast.Constant(value=datetime(2024, 1, 2, tzinfo=UTC)),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        # Read the table the test leg does not read by default, so the settings only match when the INSERT
        # forwards the job's modifiers instead of asking the team.
        modifiers = HogQLQueryModifiers(useNewEventsSchema=not CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA)
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, modifiers=modifiers
        )

        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute"
        ) as mock_execute:
            run_lazy_computation_insert(self.team, job, query_info)

        assert mock_execute.call_count == 1
        settings = mock_execute.call_args.kwargs["settings"]
        assert settings == _get_insert_settings(
            self.team.pk, LazyComputationTable.PREAGGREGATION_RESULTS, modifiers=modifiers
        )
        assert ("json_type_escape_dots_in_keys" in settings) == (not CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA)


class TestInsertsReportRowsWritten(BaseTest):
    """Both insert wrappers must hand `sync_execute`'s row count back to the executor.

    The empty-window cap keys entirely on this return value, and `None` is deliberately read as
    "no claim of emptiness" — so a wrapper that stopped returning would disable the cap silently,
    with no exception and no failing assertion anywhere else.
    """

    INSERT_QUERY = TestInsertSettingsAppliedToInserts.INSERT_QUERY

    def _pending_job(self) -> PreaggregationJob:
        return PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )

    def _query_info(self) -> LazyComputationQuery:
        query = parse_select(
            self.INSERT_QUERY,
            placeholders={
                "time_window_min": ast.Constant(value=datetime(2024, 1, 1, tzinfo=UTC)),
                "time_window_max": ast.Constant(value=datetime(2024, 1, 2, tzinfo=UTC)),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return LazyComputationQuery(query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS)

    @parameterized.expand([("productive", 42, 42), ("empty_passthrough", [], 0), ("empty_none", None, 0)])
    def test_ast_insert_returns_rows_written(self, _name, sync_execute_result, expected):
        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute",
            return_value=sync_execute_result,
        ):
            assert run_lazy_computation_insert(self.team, self._pending_job(), self._query_info()) == expected

    @parameterized.expand([("productive", 42, 42), ("empty_passthrough", [], 0), ("empty_none", None, 0)])
    def test_manual_insert_returns_rows_written(self, _name, sync_execute_result, expected):
        # `_run_manual_insert` is a closure inside ensure_precomputed, so drive it the way the
        # executor does and read the count back off the capped TTL.
        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute",
            return_value=sync_execute_result,
        ):
            result = ensure_precomputed(
                team=self.team,
                insert_query=self.INSERT_QUERY,
                time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                ttl_seconds=7 * 24 * 60 * 60,
                empty_result_ttl_seconds=60 * 60,
            )

        assert result.ready is True
        job = PreaggregationJob.objects.get(id=result.job_ids[0])
        assert job.expires_at is not None
        expires_in = (job.expires_at - django_timezone.now()).total_seconds()
        # Only a reported 0 caps the TTL; 42 and None must leave the 7-day band alone.
        assert abs(expires_in - (60 * 60 if expected == 0 else 7 * 24 * 60 * 60)) < 100


class TestMaxWindowDaysCap(SimpleTestCase):
    def test_parse_carries_max_window_days(self):
        assert parse_ttl_schedule(3600, max_window_days=2).max_window_days == 2
        assert parse_ttl_schedule({"default": 3600}, "UTC", max_window_days=1).max_window_days == 1
        assert parse_ttl_schedule(3600).max_window_days is None

    def test_cap_splits_merged_range_at_any_age(self):
        schedule = TtlSchedule(rules=[], default_ttl_seconds=3600, max_window_days=1)
        # an OLD 7-day range (uniform default TTL) must still split into 7 one-day jobs
        ranges = [(datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 1, 8, tzinfo=UTC))]
        result = split_ranges_by_ttl(ranges, schedule)
        assert len(result) == 7
        assert all((end - start) == timedelta(days=1) for start, end, _ in result)
        assert result[0][0] == datetime(2020, 1, 1, tzinfo=UTC)
        assert result[-1][1] == datetime(2020, 1, 8, tzinfo=UTC)
        for prev, nxt in zip(result, result[1:]):
            assert prev[1] == nxt[0]

    def test_no_cap_merges_whole_range(self):
        schedule = TtlSchedule(rules=[], default_ttl_seconds=3600, max_window_days=None)
        ranges = [(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 8, tzinfo=UTC))]
        assert split_ranges_by_ttl(ranges, schedule) == [
            (datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 8, tzinfo=UTC), 3600)
        ]

    def test_jitter_does_not_affect_merging(self):
        # If jitter leaked into the TTLs this function merges on, every daily window would
        # get a distinct TTL and this backfill would split into 14 daily jobs, not two.
        schedule = TtlSchedule(rules=[], default_ttl_seconds=3600, max_window_days=7, default_ttl_jitter_seconds=86400)
        ranges = [(datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 1, 15, tzinfo=UTC))]
        assert split_ranges_by_ttl(ranges, schedule) == [
            (datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 1, 8, tzinfo=UTC), 3600),
            (datetime(2020, 1, 8, tzinfo=UTC), datetime(2020, 1, 15, tzinfo=UTC), 3600),
        ]


class TestExecuteOOMAndBudget(ClickhouseTestMixin, BaseTest):
    def _query_info(self) -> LazyComputationQuery:
        s = parse_select(
            """
            SELECT toStartOfDay(timestamp) as time_window_start, [] as breakdown_value,
                   uniqExactState(person_id) as uniq_exact_state
            FROM events WHERE event = '$pageview' GROUP BY time_window_start
            """
        )
        assert isinstance(s, ast.SelectQuery)
        return LazyComputationQuery(query=s, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC")

    def test_surfaces_memory_exceeded_on_oom(self):
        def oom_insert(_t, _j) -> None:
            raise ServerException(message="Memory limit (total) exceeded", code=241)

        result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=self._query_info(),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=oom_insert,
        )
        assert result.ready is False
        assert result.memory_exceeded is True
        assert result.capacity_rejected is False

    def test_surfaces_capacity_rejected_on_too_many_simultaneous_queries(self):
        def rejected_insert(_t, _j) -> None:
            raise ServerException(message="Too many simultaneous queries", code=202)

        result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=self._query_info(),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=rejected_insert,
        )
        assert result.ready is False
        assert result.capacity_rejected is True
        assert result.memory_exceeded is False

    def test_oom_is_not_retried(self):
        calls: list = []

        def oom_insert(_t, job) -> None:
            calls.append(job.id)
            raise ServerException(message="Memory limit (total) exceeded", code=241)

        LazyComputationExecutor(max_retries=1).execute(
            team=self.team,
            query_info=self._query_info(),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=oom_insert,
        )
        # 241 is non-retryable → exactly one attempt, no second OOM
        assert len(calls) == 1

    def test_memory_exceeded_false_for_non_oom(self):
        def syntax_insert(_t, _j) -> None:
            raise ServerException(message="Syntax error", code=62)

        result = LazyComputationExecutor().execute(
            team=self.team,
            query_info=self._query_info(),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 2, tzinfo=UTC),
            run_insert=syntax_insert,
        )
        assert result.ready is False
        assert result.memory_exceeded is False

    def test_bails_mid_loop_when_budget_exhausted(self):
        # max_window_days=1 over a 7-day range → 7 one-day inline inserts; a spent wait
        # budget must stop the loop before running the whole set back-to-back.
        calls: list = []

        def slow_insert(_t, job) -> None:
            calls.append(job.id)
            time_mod.sleep(0.1)

        schedule = TtlSchedule(rules=[], default_ttl_seconds=3600, max_window_days=1)
        result = LazyComputationExecutor(wait_timeout_seconds=0.5, ttl_schedule=schedule).execute(
            team=self.team,
            query_info=self._query_info(),
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 8, tzinfo=UTC),
            run_insert=slow_insert,
        )
        assert result.ready is False
        assert any("Timeout" in e for e in result.errors)
        assert 1 <= len(calls) < 7


class TestCheckOnlyMode(BaseTest):
    """`run_inserts=False`: a user-facing read is either served from covering READY
    jobs or told `ready=False` immediately — it must never create jobs, run inserts,
    or block on another executor's pending job (the inline-backfill self-DoS)."""

    def _execute(self, start: datetime, end: datetime) -> LazyComputationResult:
        query = parse_select("SELECT 1")
        assert isinstance(query, ast.SelectQuery)
        query_info = LazyComputationQuery(
            query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC"
        )

        def forbidden_insert(team, job):
            raise AssertionError("check-only mode must never run inserts")

        return LazyComputationExecutor(run_inserts=False).execute(
            team=self.team,
            query_info=query_info,
            start=start,
            end=end,
            run_insert=forbidden_insert,
        )

    def _ready_job(self, start: datetime, end: datetime) -> PreaggregationJob:
        query = parse_select("SELECT 1")
        assert isinstance(query, ast.SelectQuery)
        return PreaggregationJob.objects.create(
            team=self.team,
            query_hash=compute_query_hash(
                LazyComputationQuery(query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC")
            ),
            time_range_start=start,
            time_range_end=end,
            status=PreaggregationJob.Status.READY,
            computed_at=django_timezone.now(),
            expires_at=django_timezone.now() + timedelta(hours=6),
        )

    def test_served_when_ready_jobs_cover_range(self):
        job = self._ready_job(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC))
        result = self._execute(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC))
        assert result.ready is True
        assert result.job_ids == [job.id]

    def test_miss_creates_no_jobs(self):
        result = self._execute(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC))
        assert result.ready is False
        assert PreaggregationJob.objects.filter(team=self.team).count() == 0

    def test_partial_coverage_is_a_miss(self):
        self._ready_job(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 2, tzinfo=UTC))
        result = self._execute(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC))
        assert result.ready is False
        assert PreaggregationJob.objects.filter(team=self.team).count() == 1  # untouched

    def test_pending_job_is_a_miss_without_waiting(self):
        job = self._ready_job(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC))
        job.status = PreaggregationJob.Status.PENDING
        job.computed_at = None
        job.save()
        started = time_mod.monotonic()
        result = self._execute(datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 3, tzinfo=UTC))
        assert result.ready is False
        assert time_mod.monotonic() - started < 5, "check-only must not block on pending jobs"


class TestPlan(BaseTest):
    NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)

    def _query_info(self) -> LazyComputationQuery:
        query = parse_select("SELECT 1")
        assert isinstance(query, ast.SelectQuery)
        return LazyComputationQuery(query=query, table=LazyComputationTable.PREAGGREGATION_RESULTS, timezone="UTC")

    def _job(
        self,
        start: datetime,
        end: datetime,
        status: PreaggregationJob.Status,
        created_hours_ago: int = 0,
        expires_in_hours: int = 6,
    ) -> PreaggregationJob:
        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash=compute_query_hash(self._query_info()),
            time_range_start=start,
            time_range_end=end,
            status=status,
            expires_at=self.NOW + timedelta(hours=expires_in_hours),
        )
        PreaggregationJob.objects.filter(id=job.id).update(created_at=self.NOW - timedelta(hours=created_hours_ago))
        return job

    @parameterized.expand(
        [
            ("covered", PreaggregationJob.Status.READY, (8, 11), True, False, []),
            ("pending", PreaggregationJob.Status.PENDING, (8, 11), False, True, []),
            ("missing_today_only", PreaggregationJob.Status.READY, (8, 10), True, False, [(10, 11)]),
            ("missing_old_window", PreaggregationJob.Status.READY, (9, 11), True, False, [(8, 9)]),
        ]
    )
    def test_plan_reports_coverage_without_writing(
        self,
        _name: str,
        status: PreaggregationJob.Status,
        job_days: tuple[int, int],
        expect_ready: bool,
        expect_pending: bool,
        expected_build_days: list[tuple[int, int]],
    ) -> None:
        with time_machine.travel(self.NOW, tick=False):
            job = self._job(
                datetime(2026, 3, job_days[0], tzinfo=UTC), datetime(2026, 3, job_days[1], tzinfo=UTC), status
            )

            plan = LazyComputationExecutor().plan(
                team=self.team, query_info=self._query_info(), start=datetime(2026, 3, 8, tzinfo=UTC), end=self.NOW
            )

        assert plan is not None
        assert plan.ready_job_ids == ((job.id,) if expect_ready else ())
        assert plan.pending_job_ids == ((job.id,) if expect_pending else ())
        assert [(r.start, r.end) for r in plan.build_ranges] == [
            (datetime(2026, 3, s, tzinfo=UTC), datetime(2026, 3, e, tzinfo=UTC)) for s, e in expected_build_days
        ]
        assert plan.servable_stale is False
        assert PreaggregationJob.objects.filter(team=self.team).count() == 1

    @parameterized.expand(
        [
            ("within_grace", 1, True),
            ("beyond_grace", 9, False),
        ]
    )
    def test_plan_applies_the_same_stale_grace_as_execute(
        self, _name: str, expired_hours_ago: int, served_stale: bool
    ) -> None:
        start, end = datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 2, tzinfo=UTC)
        with time_machine.travel(self.NOW, tick=False):
            stale_job = self._job(
                start,
                end,
                PreaggregationJob.Status.READY,
                created_hours_ago=expired_hours_ago + 1,
                expires_in_hours=-expired_hours_ago,
            )
            executor = LazyComputationExecutor(
                ttl_schedule=TtlSchedule.from_seconds(60 * 60), stale_while_revalidate_seconds=6 * 60 * 60
            )

            plan = executor.plan(team=self.team, query_info=self._query_info(), start=start, end=end)
            result = executor.execute(
                team=self.team, query_info=self._query_info(), start=start, end=end, run_insert=lambda t, j: 1
            )

        assert plan is not None
        assert plan.servable_stale is served_stale
        assert result.stale is served_stale
        if served_stale:
            assert plan.ready_job_ids == (stale_job.id,)
            assert plan.build_ranges == ()
        else:
            assert [(r.start, r.end) for r in plan.build_ranges] == [(start, end)]

    def test_plan_reports_the_ready_job_that_a_newer_pending_job_overlaps(self) -> None:
        start, end = datetime(2026, 3, 8, tzinfo=UTC), datetime(2026, 3, 9, tzinfo=UTC)
        with time_machine.travel(self.NOW, tick=False):
            ready_job = self._job(start, end, PreaggregationJob.Status.READY, created_hours_ago=2)
            pending_job = self._job(start, end, PreaggregationJob.Status.PENDING, created_hours_ago=1)
            executor = LazyComputationExecutor(wait_timeout_seconds=5.0, poll_interval_seconds=0.05)

            plan = executor.plan(team=self.team, query_info=self._query_info(), start=start, end=end)
            # The PENDING job never started in ClickHouse, so execute() marks it stale and serves the READY job.
            result = executor.execute(
                team=self.team, query_info=self._query_info(), start=start, end=end, run_insert=lambda t, j: 1
            )

        assert plan is not None
        assert plan.ready_job_ids == (ready_job.id,)
        assert plan.pending_job_ids == (pending_job.id,)
        assert result.job_ids == [ready_job.id]

    def test_plan_is_none_before_the_retention_floor(self) -> None:
        with time_machine.travel(self.NOW, tick=False):
            plan = LazyComputationExecutor(events_retention_months=1).plan(
                team=self.team,
                query_info=self._query_info(),
                start=datetime(2026, 1, 1, tzinfo=UTC),
                end=datetime(2026, 1, 2, tzinfo=UTC),
            )

        assert plan is None


class TestBuildsKeepTheirEventsTable(BaseTest):
    INSERT_QUERY = TestInsertSettingsAppliedToInserts.INSERT_QUERY

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_a_switched_persons_build_gets_a_job_of_its_own(self) -> None:
        with (
            override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA", False),
            patch(
                "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute",
                return_value=0,
            ) as execute,
        ):
            legacy = ensure_precomputed(
                team=self.team,
                insert_query=self.INSERT_QUERY,
                time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                ttl_seconds=7 * 24 * 60 * 60,
            )
            assert "events_json" not in execute.call_args.args[0]
            with new_events_schema_for_request():
                native = ensure_precomputed(
                    team=self.team,
                    insert_query=self.INSERT_QUERY,
                    time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
                    time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
                    ttl_seconds=7 * 24 * 60 * 60,
                )
            assert "events_json" in execute.call_args.args[0]
        # The two builds read different tables, so neither may be served the other's rows.
        assert set(legacy.job_ids).isdisjoint(native.job_ids)

    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=False)
    def test_an_ast_build_prints_the_table_its_job_identity_names(self) -> None:
        job = PreaggregationJob.objects.create(
            team=self.team,
            query_hash="test_hash",
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 2, tzinfo=UTC),
            status=PreaggregationJob.Status.PENDING,
            expires_at=django_timezone.now() + timedelta(days=7),
        )
        query = parse_select(
            self.INSERT_QUERY,
            placeholders={
                "time_window_min": ast.Constant(value=datetime(2024, 1, 1, tzinfo=UTC)),
                "time_window_max": ast.Constant(value=datetime(2024, 1, 2, tzinfo=UTC)),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        # The query that made the job pinned the legacy table, so the building person's cookie must not change
        # what the build reads.
        query_info = LazyComputationQuery(
            query=query,
            table=LazyComputationTable.PREAGGREGATION_RESULTS,
            modifiers=HogQLQueryModifiers(useNewEventsSchema=False),
        )
        with (
            override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA", False),
            new_events_schema_for_request(),
            patch(
                "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute",
                return_value=0,
            ) as execute,
        ):
            run_lazy_computation_insert(self.team, job, query_info)
        assert "events_json" not in execute.call_args.args[0]
