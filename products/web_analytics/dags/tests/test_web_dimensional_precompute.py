import os
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

import dagster
from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers, SessionTableVersion

from posthog.models import Organization, Team

from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import LazyComputationResult
from products.analytics_platform.backend.models.preaggregation_job import PreaggregationJob
from products.web_analytics.backend.hogql_queries.web_dimensional_precompute import (
    DEFAULT_ROLLOUT_TEAM_IDS_BY_REGION,
    DIMENSIONAL_TTL_SECONDS,
    SELECTED_TEAM_IDS_ENV_VAR,
    DimensionalLayout,
    dimensional_team_ids,
    dimensional_ttl_schedule,
)
from products.web_analytics.dags.web_dimensional_precompute import (
    BOUNCES_TABLE,
    BY_DAY_TEAM_IDS_ENV_VAR,
    PRECOMPUTE_CHUNK_DAYS,
    PRECOMPUTE_WINDOW_DAYS,
    SCHEDULE_INTERVAL_MINUTES,
    STATS_TABLE,
    DimensionalPrecomputeRun,
    TimeSpan,
    check_web_dimensional_precompute_coverage,
    chunk_ranges,
    ensure_web_dimensional_by_day_precompute_op,
    ensure_web_dimensional_precompute,
    precompute_window,
    summarize_coverage,
    team_window,
    web_dimensional_by_day_precompute_job,
    web_dimensional_precompute_job,
)

_READY = LazyComputationResult(ready=True, job_ids=[uuid.uuid4()])
_NOT_READY = LazyComputationResult(ready=False, job_ids=[], errors=["Max retries (1) exceeded: boom"])

_NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)
_TODAY = datetime(2026, 10, 19, tzinfo=UTC)


def _day(offset: int) -> datetime:
    return _TODAY + timedelta(days=offset)


def _ready_job(start: int, end: int, built_minutes_ago: int, ttl_minutes: int) -> PreaggregationJob:
    built_at = _NOW - timedelta(minutes=built_minutes_ago)
    return PreaggregationJob(
        team_id=1,
        time_range_start=_day(start),
        time_range_end=_day(end),
        query_hash="hash",
        status=PreaggregationJob.Status.READY,
        created_at=built_at,
        computed_at=built_at,
        expires_at=built_at + timedelta(minutes=ttl_minutes),
    )


_IS_CLOUD = "products.web_analytics.backend.hogql_queries.web_dimensional_precompute.is_cloud"
_CLOUD_DEPLOYMENT = "products.web_analytics.backend.hogql_queries.web_dimensional_precompute.settings.CLOUD_DEPLOYMENT"

# Patch chunking to a single chunk so call counts are deterministic in the op tests.
_SINGLE_CHUNK = "products.web_analytics.dags.web_dimensional_precompute.PRECOMPUTE_CHUNK_DAYS"


class TestChunkRanges:
    def test_splits_newest_first_and_bounds_each_chunk(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 31, tzinfo=UTC)
        chunks = chunk_ranges(start, end, 7)
        # Newest first, each <= 7 days, contiguous, fully covering [start, end].
        assert chunks[0][1] == end
        assert chunks[-1][0] == start
        assert all((c_end - c_start).days <= 7 for c_start, c_end in chunks)
        for newer, older in zip(chunks, chunks[1:]):
            assert older[1] == newer[0]  # contiguous
        assert len(chunks) == 5  # 30 days / 7

    def test_single_chunk_when_window_fits(self):
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 5, tzinfo=UTC)
        assert chunk_ranges(start, end, 90) == [(start, end)]

    def test_default_chunk_is_one_day(self):
        # Conservative default: each INSERT scans a single day to bound CH memory.
        assert PRECOMPUTE_CHUNK_DAYS == 1


class TestPrecomputeWindow:
    @pytest.mark.parametrize(
        "timezone", ["UTC", "Etc/GMT+12", "America/Los_Angeles", "Asia/Tokyo", "Pacific/Kiritimati"]
    )
    @pytest.mark.parametrize("utc_hour", [0, 5, 11, 13, 23])
    def test_window_holds_a_minus_90d_read_in_any_timezone(self, timezone: str, utc_hour: int):
        now = datetime(2026, 10, 19, utc_hour, 30, tzinfo=UTC)
        tz = ZoneInfo(timezone)
        local_today = now.astimezone(tz).date()
        read_start = datetime.combine(local_today - timedelta(days=90), time(), tzinfo=tz)

        window = precompute_window(now)

        assert window.start <= read_start
        assert window.end > now
        assert window.end == window.start + timedelta(days=PRECOMPUTE_WINDOW_DAYS)


class TestTeamWindow(SimpleTestCase):
    _WINDOW = TimeSpan(start=datetime(2026, 9, 1, tzinfo=UTC), end=datetime(2026, 11, 1, tzinfo=UTC))
    _FLOOR = datetime(2026, 10, 1, tzinfo=UTC)

    @parameterized.expand(
        [
            ("sessions_v2_keeps_the_window", SessionTableVersion.V2, "US", _WINDOW.start),
            ("sessions_v3_starts_at_the_floor", SessionTableVersion.V3, "US", _FLOOR),
            ("sessions_v3_without_a_backfill_is_empty", SessionTableVersion.V3, "EU", _WINDOW.end),
        ]
    )
    def test_window_starts_at_the_sessions_coverage_floor(self, _name, session_table_version, region, expected_start):
        with (
            patch(
                "products.web_analytics.dags.web_dimensional_precompute.dimensional_insert_modifiers",
                return_value=HogQLQueryModifiers(sessionTableVersion=session_table_version),
            ),
            patch(
                "products.web_analytics.backend.hogql_queries.web_dimensional_precompute.is_cloud", return_value=True
            ),
            patch.dict(
                "products.web_analytics.backend.hogql_queries.web_dimensional_precompute.SESSIONS_V3_COVERAGE_START_BY_REGION",
                {"US": self._FLOOR},
                clear=True,
            ),
            override_settings(CLOUD_DEPLOYMENT=region),
        ):
            window = team_window(MagicMock(), self._WINDOW)

        assert window == TimeSpan(start=expected_start, end=self._WINDOW.end)


class TestSummarizeCoverage(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "two_day_job_covers_both_days",
                [_ready_job(-3, -1, 600, 90 * 24 * 60), _ready_job(-1, 0, 600, 24 * 60), _ready_job(0, 1, 10, 60)],
                (),
                10 * 60,
            ),
            (
                "gap_reports_the_missing_day",
                [_ready_job(-3, -2, 600, 90 * 24 * 60), _ready_job(-1, 0, 600, 24 * 60), _ready_job(0, 1, 10, 60)],
                (date(2026, 10, 17),),
                10 * 60,
            ),
            (
                "expired_job_outside_the_grace_is_missing",
                [_ready_job(-3, -1, 600, 90 * 24 * 60), _ready_job(-1, 0, 48 * 60, 24 * 60), _ready_job(0, 1, 10, 60)],
                (date(2026, 10, 18),),
                10 * 60,
            ),
            (
                "stale_today_reports_lag",
                [_ready_job(-3, 0, 600, 90 * 24 * 60), _ready_job(0, 1, 180, 60), _ready_job(0, 1, 240, 60)],
                (date(2026, 10, 19),),
                180 * 60,
            ),
            (
                "job_past_the_schedule_ttl_is_missing_despite_a_longer_stored_expiry",
                [
                    _ready_job(-3, -1, 100 * 24 * 60, 200 * 24 * 60),
                    _ready_job(-1, 0, 600, 24 * 60),
                    _ready_job(0, 1, 10, 60),
                ],
                (date(2026, 10, 16), date(2026, 10, 17)),
                10 * 60,
            ),
            ("no_jobs", [], (date(2026, 10, 16), date(2026, 10, 17), date(2026, 10, 18), date(2026, 10, 19)), None),
        ]
    )
    def test_reports_missing_days_and_today_lag(self, _name, jobs, expected_missing, expected_lag):
        with time_machine.travel(_NOW, tick=False):
            ttl_schedule = dimensional_ttl_schedule()
        coverage = summarize_coverage(
            team_id=1,
            table=STATS_TABLE,
            ready_jobs=jobs,
            window=TimeSpan(start=_day(-3), end=_day(1)),
            current_day=_NOW.date(),
            now=_NOW,
            ttl_schedule=ttl_schedule,
        )

        assert coverage.missing_days == expected_missing
        assert coverage.today_lag_seconds == expected_lag
        assert coverage.covered_days == 4 - len(expected_missing)
        assert coverage.healthy == (not expected_missing and expected_lag is not None)


class TestGetSelectedTeamIds:
    def test_env_override_parses_comma_separated_ids(self):
        with patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: "2, 47074 ,55348"}):
            assert dimensional_team_ids() == [2, 47074, 55348]

    def test_env_override_skips_blank_and_invalid(self):
        with patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: " , abc, 2 ,"}):
            assert dimensional_team_ids() == [2]

    def test_env_set_empty_disables(self):
        # An explicit empty value disables the job even on cloud.
        with patch(_IS_CLOUD, return_value=True), patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: ""}):
            assert dimensional_team_ids() == []

    @parameterized.expand([("US",), ("EU",)])
    def test_unset_uses_region_default_on_cloud(self, region: str):
        with (
            patch(_IS_CLOUD, return_value=True),
            patch(_CLOUD_DEPLOYMENT, region),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(SELECTED_TEAM_IDS_ENV_VAR, None)
            assert dimensional_team_ids() == DEFAULT_ROLLOUT_TEAM_IDS_BY_REGION[region]

    def test_unset_unknown_region_is_empty(self):
        # A region without a default entry must not fall back to another region's list.
        with (
            patch(_IS_CLOUD, return_value=True),
            patch(_CLOUD_DEPLOYMENT, "DEV"),
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop(SELECTED_TEAM_IDS_ENV_VAR, None)
            assert dimensional_team_ids() == []

    def test_unset_is_empty_off_cloud(self):
        with patch(_IS_CLOUD, return_value=False), patch.dict(os.environ, {}, clear=False):
            os.environ.pop(SELECTED_TEAM_IDS_ENV_VAR, None)
            assert dimensional_team_ids() == []


class TestEnsureWebDimensionalPrecomputeOp(APIBaseTest):
    """Orchestration-shaped tests; the ensure_* functions are patched so no
    ClickHouse traffic is needed."""

    def setUp(self):
        super().setUp()
        # The day-partitioned copy is off here, so the call counts cover the current tables only.
        env_patcher = patch.dict(os.environ, {BY_DAY_TEAM_IDS_ENV_VAR: ""})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def _make_team(self, name: str) -> Team:
        org = Organization.objects.create(name=name)
        return Team.objects.create(organization=org, name=f"{name}-team")

    @patch(
        "products.web_analytics.dags.web_dimensional_precompute.ensure_web_bounces_dimensional_precomputed",
        return_value=_READY,
    )
    @patch(
        "products.web_analytics.dags.web_dimensional_precompute.ensure_web_stats_dimensional_precomputed",
        return_value=_READY,
    )
    @patch(_SINGLE_CHUNK, PRECOMPUTE_WINDOW_DAYS)  # one chunk → one ensure call per team/table
    def test_drives_both_tables_for_every_selected_team(self, stats_mock, bounces_mock):
        t1 = self._make_team("A")
        t2 = self._make_team("B")
        with patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: f"{t1.pk},{t2.pk}"}):
            result = ensure_web_dimensional_precompute(dagster.build_op_context())

        assert (result.teams, result.failures, result.team_ids) == (2, 0, (t1.pk, t2.pk))
        assert set(result.sample_job_ids) == {
            (t1.pk, STATS_TABLE),
            (t1.pk, BOUNCES_TABLE),
            (t2.pk, STATS_TABLE),
            (t2.pk, BOUNCES_TABLE),
        }
        assert stats_mock.call_count == 2
        assert bounces_mock.call_count == 2
        warmed_teams = {call.args[0].pk for call in stats_mock.call_args_list}
        assert warmed_teams == {t1.pk, t2.pk}
        start, end = stats_mock.call_args_list[0].args[1], stats_mock.call_args_list[0].args[2]
        assert (end - start).days == PRECOMPUTE_WINDOW_DAYS

    @patch(
        "products.web_analytics.dags.web_dimensional_precompute.ensure_web_bounces_dimensional_precomputed",
        return_value=_READY,
    )
    @patch(
        "products.web_analytics.dags.web_dimensional_precompute.ensure_web_stats_dimensional_precomputed",
        return_value=_READY,
    )
    def test_day_partitioned_copy_is_filled_only_by_its_own_job(self, stats_mock, bounces_mock):
        t1 = self._make_team("A")
        t2 = self._make_team("B")
        with patch.dict(
            os.environ, {SELECTED_TEAM_IDS_ENV_VAR: f"{t1.pk},{t2.pk}", BY_DAY_TEAM_IDS_ENV_VAR: str(t1.pk)}
        ):
            result = ensure_web_dimensional_precompute(dagster.build_op_context())
            current_calls = {
                (c.args[0].pk, c.kwargs["layout"]) for m in (stats_mock, bounces_mock) for c in m.call_args_list
            }
            stats_mock.reset_mock()
            bounces_mock.reset_mock()
            ensure_web_dimensional_by_day_precompute_op(dagster.build_op_context())
            copy_calls = {
                (c.args[0].pk, c.kwargs["layout"]) for m in (stats_mock, bounces_mock) for c in m.call_args_list
            }

        assert result.failures == 0
        assert current_calls == {(t1.pk, DimensionalLayout.BY_JOB), (t2.pk, DimensionalLayout.BY_JOB)}
        assert copy_calls == {(t1.pk, DimensionalLayout.BY_DAY)}

    @patch(
        "products.web_analytics.dags.web_dimensional_precompute.ensure_web_bounces_dimensional_precomputed",
        return_value=_READY,
    )
    @patch(
        "products.web_analytics.dags.web_dimensional_precompute.ensure_web_stats_dimensional_precomputed",
        return_value=_READY,
    )
    def test_chunking_issues_multiple_bounded_calls(self, stats_mock, bounces_mock):
        # Chunking bounds each ensure call to <= chunk_days so no single INSERT
        # scans the whole window. Exercised here with a 7-day chunk for clarity.
        t1 = self._make_team("A")
        calls: list[tuple[str, datetime]] = []

        def record(table: str):
            def ensure(_team: Team, start: datetime, _end: datetime, **_kwargs) -> LazyComputationResult:
                calls.append((table, start))
                return _READY

            return ensure

        stats_mock.side_effect = record("stats")
        bounces_mock.side_effect = record("bounces")
        with (
            time_machine.travel("2026-10-14T20:21:00Z", tick=False),
            patch(_SINGLE_CHUNK, 7),
            patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: f"{t1.pk}"}),
        ):
            ensure_web_dimensional_precompute(dagster.build_op_context())
        chunks = [(s, e) for _t, s, e in (c.args for c in stats_mock.call_args_list)]
        assert len(chunks) > 1
        # A read needs both tables for a day, so each chunk builds both before the next, newest first.
        starts = [start for _table, start in calls[::2]]
        assert [table for table, _start in calls] == ["stats", "bounces"] * len(chunks)
        assert [start for _table, start in calls[1::2]] == starts
        assert starts == sorted(starts, reverse=True)
        assert all((e - s).days <= 7 for s, e in chunks)
        # A chunk that straddles UTC midnight makes the framework merge two missing days into one
        # INSERT, so every boundary must sit on a UTC midnight even when the run starts mid-day.
        assert all(b == b.replace(hour=0, minute=0, second=0, microsecond=0) for chunk in chunks for b in chunk)

    @parameterized.expand([("raises", RuntimeError("boom")), ("returns_not_ready", _NOT_READY)])
    @patch(
        "products.web_analytics.dags.web_dimensional_precompute.ensure_web_bounces_dimensional_precomputed",
        return_value=_READY,
    )
    @patch("products.web_analytics.dags.web_dimensional_precompute.ensure_web_stats_dimensional_precomputed")
    @patch(_SINGLE_CHUNK, PRECOMPUTE_WINDOW_DAYS)
    def test_one_team_failure_does_not_poison_others(self, _name, failure, stats_mock, bounces_mock):
        t1 = self._make_team("A")
        t2 = self._make_team("B")

        def stats_side_effect(team, start, end, **_kwargs):
            if team.pk != t1.pk:
                return _READY
            if isinstance(failure, Exception):
                raise failure
            return failure

        stats_mock.side_effect = stats_side_effect

        with patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: f"{t1.pk},{t2.pk}"}):
            result = ensure_web_dimensional_precompute(dagster.build_op_context())

        assert (result.teams, result.failures) == (2, 1)
        assert (t1.pk, STATS_TABLE) not in result.sample_job_ids
        assert (t2.pk, STATS_TABLE) in result.sample_job_ids
        assert stats_mock.call_count == 2
        assert bounces_mock.call_count == 2

    @parameterized.expand([("empty_allowlist", ""), ("missing_team", "999999999")])
    @patch("products.web_analytics.dags.web_dimensional_precompute.ensure_web_bounces_dimensional_precomputed")
    @patch("products.web_analytics.dags.web_dimensional_precompute.ensure_web_stats_dimensional_precomputed")
    def test_no_enrolled_team_is_a_noop(self, _name, allowlist, stats_mock, bounces_mock):
        # A non-existent team id in the allowlist is logged and skipped, not fatal.
        with patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: allowlist}):
            result = ensure_web_dimensional_precompute(dagster.build_op_context())
        assert (result.teams, result.failures, result.team_ids) == (0, 0, ())
        stats_mock.assert_not_called()
        bounces_mock.assert_not_called()

    @parameterized.expand(
        [("current", web_dimensional_precompute_job), ("copy", web_dimensional_by_day_precompute_job)]
    )
    def test_job_has_owner_and_runtime_tags(self, _name, job):
        assert job.tags["owner"] == "team-analytics"
        assert "dagster/max_runtime" in job.tags

    def test_current_day_job_expires_before_the_next_run(self):
        assert DIMENSIONAL_TTL_SECONDS["0d"] < SCHEDULE_INTERVAL_MINUTES * 60


class TestCheckWebDimensionalPrecomputeCoverageOp(APIBaseTest):
    def _create_jobs(self, query_hash: str, today_built_minutes_ago: int, now: datetime = _NOW) -> PreaggregationJob:
        window = precompute_window(now)
        today = window.end - timedelta(days=1)
        PreaggregationJob.objects.create(
            team=self.team,
            time_range_start=window.start,
            time_range_end=today,
            query_hash=query_hash,
            status=PreaggregationJob.Status.READY,
            computed_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=60),
        )
        built_at = now - timedelta(minutes=today_built_minutes_ago)
        return PreaggregationJob.objects.create(
            team=self.team,
            time_range_start=today,
            time_range_end=window.end,
            query_hash=query_hash,
            status=PreaggregationJob.Status.READY,
            computed_at=built_at,
            expires_at=built_at + timedelta(hours=1),
        )

    def _run(self, sample_job_ids: dict[tuple[int, str], str], failures: int = 0) -> DimensionalPrecomputeRun:
        return DimensionalPrecomputeRun(
            teams=1,
            failures=failures,
            team_ids=(self.team.pk,),
            sample_job_ids=sample_job_ids,
            window=precompute_window(_NOW),
            current_day=_NOW.date(),
        )

    @parameterized.expand([("fresh_today", 10, False), ("today_not_rebuilt", 3 * 60, True)])
    def test_fails_the_run_on_incomplete_coverage(self, _name, today_built_minutes_ago, expect_failure):
        stats_job = self._create_jobs("stats-hash", 10)
        bounces_job = self._create_jobs("bounces-hash", today_built_minutes_ago)
        run = self._run(
            {
                (self.team.pk, STATS_TABLE): str(stats_job.id),
                (self.team.pk, BOUNCES_TABLE): str(bounces_job.id),
            }
        )

        with time_machine.travel(_NOW, tick=False):
            if expect_failure:
                with pytest.raises(dagster.Failure, match=f"team={self.team.pk} table={BOUNCES_TABLE}"):
                    check_web_dimensional_precompute_coverage(dagster.build_op_context(), run)
            else:
                check_web_dimensional_precompute_coverage(dagster.build_op_context(), run)

    def test_table_without_a_ready_result_this_run_fails(self):
        stats_job = self._create_jobs("stats-hash", 10)
        self._create_jobs("bounces-hash", 10)
        run = self._run({(self.team.pk, STATS_TABLE): str(stats_job.id)}, failures=1)

        with time_machine.travel(_NOW, tick=False), pytest.raises(dagster.Failure, match=BOUNCES_TABLE):
            check_web_dimensional_precompute_coverage(dagster.build_op_context(), run)

    def test_team_without_sessions_history_in_the_window_is_not_checked(self):
        # The writer builds nothing for a sessions v3 team in a region the v3 backfill has not reached, so the
        # check must not report its empty window as missing days on every run.
        self.team.modifiers = {"sessionTableVersion": "v3"}
        self.team.save()

        with (
            time_machine.travel(_NOW, tick=False),
            patch(
                "products.web_analytics.backend.hogql_queries.web_dimensional_precompute.is_cloud", return_value=True
            ),
            override_settings(CLOUD_DEPLOYMENT="EU"),
        ):
            check_web_dimensional_precompute_coverage(dagster.build_op_context(), self._run({}))

    @patch(_SINGLE_CHUNK, PRECOMPUTE_WINDOW_DAYS)
    def test_run_crossing_utc_midnight_checks_the_writers_day(self):
        # The writers finish before midnight and the check runs after it. The new UTC day has no job
        # yet, and the check must not report it as missing.
        writer_now = datetime(2026, 10, 19, 23, 50, tzinfo=UTC)
        stats_job = self._create_jobs("stats-hash", 10, now=writer_now)
        bounces_job = self._create_jobs("bounces-hash", 10, now=writer_now)

        with (
            time_machine.travel(writer_now, tick=False),
            patch(
                "products.web_analytics.dags.web_dimensional_precompute.ensure_web_stats_dimensional_precomputed",
                return_value=LazyComputationResult(ready=True, job_ids=[stats_job.id]),
            ),
            patch(
                "products.web_analytics.dags.web_dimensional_precompute.ensure_web_bounces_dimensional_precomputed",
                return_value=LazyComputationResult(ready=True, job_ids=[bounces_job.id]),
            ),
            patch.dict(os.environ, {SELECTED_TEAM_IDS_ENV_VAR: str(self.team.pk)}),
        ):
            run = ensure_web_dimensional_precompute(dagster.build_op_context())

        assert (run.window.end, run.current_day) == (datetime(2026, 10, 20, tzinfo=UTC), date(2026, 10, 19))

        with time_machine.travel(writer_now + timedelta(minutes=15), tick=False):
            check_web_dimensional_precompute_coverage(dagster.build_op_context(), run)
