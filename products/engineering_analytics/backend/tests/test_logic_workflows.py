import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from functools import partial
from itertools import count
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from posthog.test.base import BaseTest
from unittest import mock

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql.database.database import Database

from posthog.models.team import Team

from products.engineering_analytics.backend.facade import api
from products.engineering_analytics.backend.facade.contracts import (
    CIEngine,
    CITimingContext,
    CITimingKind,
    CITimingSample,
    DeliveryStage,
    NotFoundError,
)
from products.engineering_analytics.backend.logic import build_workflow_health
from products.engineering_analytics.backend.logic._shared import _parse_date
from products.engineering_analytics.backend.logic.queries._buckets import Bucketing, Granularity
from products.engineering_analytics.backend.logic.queries._curated import CuratedGitHubSource
from products.engineering_analytics.backend.logic.queries._workflow_filters import UNPAGED_SCAN_LIMIT
from products.engineering_analytics.backend.logic.queries.pr_cost import query_cost_per_merge_series, query_pr_cost
from products.engineering_analytics.backend.logic.queries.workflow_flakiness import query_workflow_flakiness
from products.engineering_analytics.backend.logic.queries.workflow_jobs import query_workflow_job
from products.engineering_analytics.backend.logic.sources import GitHubTables
from products.engineering_analytics.backend.logic.views.source_schema import (
    ISSUE_EVENTS_COLUMNS,
    PULL_REQUESTS_COLUMNS,
    TRUNK_MERGE_QUEUE_COLUMNS,
    WORKFLOW_JOBS_COLUMNS,
    WORKFLOW_RUNS_COLUMNS,
)
from products.engineering_analytics.backend.tests._github_fixtures import (
    _depot_attempt_row,
    _issue_event_row,
    _pr_row,
    _run_row,
    _trunk_queue_row,
    connect_github_source_without_data,
    create_trunk_source,
)
from products.engineering_analytics.backend.tests._logic_helpers import (
    _RUN_QUERY,
    _ago,
    _ago_offset_with_duration,
    _ago_with_duration,
    _dt,
    _EndpointsWarehouseMixin,
    _job_row,
    _resp,
    _seed_now,
)


class TestWorkflowEndpointMapping(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        # The source resolver must succeed before the mocked query runs.
        connect_github_source_without_data(self.team)

    @parameterized.expand([(api.get_workflow_run,), (api.get_run_failure_logs,)])
    def test_unknown_run_raises_not_found(self, read: Callable[..., object]) -> None:
        with mock.patch(_RUN_QUERY, return_value=_resp([])), pytest.raises(NotFoundError):
            read(team=self.team, run_id=99999)

    @parameterized.expand(
        [
            # Depot CI lists a job that a later attempt did not re-run under that attempt too, with the same id.
            ("depot_job_listed_under_two_attempts", [(1, 0, "depot_ci"), (2, 1, "depot_ci")], "attempt-1"),
            ("one_id_in_two_engines", [(1, 0, "depot_ci"), (1, 0, "github_actions")], None),
        ]
    )
    def test_workflow_job_lookup_is_ambiguous_only_across_engines(
        self, _name: str, listings: list[tuple[int, int, str]], native_attempt_id: str | None
    ) -> None:
        started = _dt("2026-01-05T10:00:00")
        rows = [
            # Mirrors the SELECT column order of the jobs query.
            (
                *(91000, 9100, attempt, "build", "completed", "success", "[]", "", started, started, 0, None, is_copy),
                *(engine, "run", "workflow", "job", f"attempt-{attempt}", "[]"),
            )
            for attempt, is_copy, engine in listings
        ]
        curated = CuratedGitHubSource(
            team=self.team, tables=GitHubTables(pull_requests="prs", workflow_runs="runs", workflow_jobs="jobs")
        )

        with mock.patch(_RUN_QUERY, return_value=_resp(rows)):
            if native_attempt_id is None:
                with pytest.raises(ValueError, match="Ambiguous job_id"):
                    query_workflow_job(curated=curated, run_id=9100, job_id=91000)
            else:
                job = query_workflow_job(curated=curated, run_id=9100, job_id=91000)
                assert job is not None and job.native_attempt_id == native_attempt_id

    def test_current_branch_health_counts_every_workflow(self) -> None:
        workflow_rows = [(f"Workflow {index}", 1, 0) for index in range(100)]
        workflow_rows.extend((f"Low-volume failure {index:02d}", 1, 1) for index in range(21))
        workflow_rows.append(("Still running", 0, 0))

        def run(sql: str, *, query_type: str, **kwargs) -> SimpleNamespace:
            if query_type == "engineering_analytics.default_branch":
                return _resp([(0, 12)])
            assert query_type == "engineering_analytics.current_branch_health"
            # HogQL caps a query with no LIMIT at 100 rows, so the query must name the ceiling.
            assert f"LIMIT {UNPAGED_SCAN_LIMIT}" in sql
            return _resp(workflow_rows)

        with mock.patch(_RUN_QUERY, side_effect=run):
            health = api.get_current_branch_health(team=self.team)

        assert health.default_branch == "main"
        assert health.settled_workflows == 121
        assert health.failing_workflows == 21
        assert health.failing_workflow_names == [f"Low-volume failure {index:02d}" for index in range(20)]

    def test_workflow_health_maps_and_nulls_empty_window(self) -> None:
        # Columns: owner, name, workflow, run_count, successful_run_count, conclusive_run_count,
        # percentile_run_count, success_rate, p50, p95, last_failure_at, completed_count, latest_failed,
        # latest_conclusion, latest_run_id, latest_run_attempt, rerun_cycles, merge_queue_run_count.
        # The mock appends ci_engine.
        rows = [
            (
                "PostHog",
                "posthog",
                "CI",
                10,
                9,
                9,
                9,
                0.9,
                120.0,
                600.0,
                _dt("2026-01-20T00:00:00"),
                8,
                0,
                "success",
                4321,
                1,
                3,
                2,
            ),
            # No completed runs: the NULL success_rate, the NaN that quantileIf returns and the '' that
            # argMaxIf defaults to must all map to None.
            ("PostHog", "posthog", "Deploy", 2, 0, 0, 0, None, float("nan"), float("nan"), None, 0, 0, "", 0, 0, 0, 0),
        ]
        # Columns: owner, name, workflow, [(bucket_start, run_count, completed, successes, failures)].
        bucket_rows = [("PostHog", "posthog", "CI", [(_seed_now() - timedelta(days=1), 10, 8, 7, 1)])]
        prev_rows = [("PostHog", "posthog", "CI", 0.95)]
        with mock.patch(
            _RUN_QUERY,
            side_effect=[_resp([(*row, "github_actions") for row in rows]), _resp(bucket_rows), _resp(prev_rows)],
        ):
            items = api.list_workflow_health(team=self.team, date_from="-30d", date_to=None)

        assert items[0].workflow_name == "CI" and items[0].success_rate == 0.9
        assert items[0].repo.owner == "PostHog" and items[0].repo.name == "posthog"
        assert items[0].granularity == "day"
        assert items[0].latest_run_failed is False
        assert items[0].latest_run_conclusion == "success"
        assert items[0].latest_run_id == 4321 and items[0].latest_run_attempt == 1
        assert items[1].latest_run_id is None and items[1].latest_run_attempt is None
        assert items[0].rerun_cycles == 3
        assert items[0].merge_queue_run_count == 2
        assert items[0].success_rate_prev == 0.95
        assert items[1].success_rate_prev is None
        assert len(items[0].buckets) >= 30
        seeded_bucket = next(entry for entry in items[0].buckets if entry.run_count > 0)
        assert (seeded_bucket.completed, seeded_bucket.successes, seeded_bucket.failures) == (8, 7, 1)
        assert all(entry.run_count == 0 for entry in items[1].buckets)
        assert items[0].p50_seconds == 120.0 and items[0].p95_seconds == 600.0
        assert items[1].success_rate is None
        assert items[1].latest_run_failed is None
        assert items[1].latest_run_conclusion is None
        assert items[1].p50_seconds is None and items[1].p95_seconds is None
        assert items[1].last_failure_at is None


class TestCostPerMergeSeries(SimpleTestCase):
    def test_pr_cost_keeps_colliding_engine_run_ids_separate(self) -> None:
        curated = mock.Mock()
        curated.job_cost_source.return_value = "(cost_source)"
        curated.run.return_value = _resp(
            [
                ("CI", 42, 1, "github_actions", 120.0, 0.016, 1, 0, 0),
                ("CI", 42, 1, "depot_ci", 60.0, 0.008, 1, 0, 0),
            ]
        )
        cost = query_pr_cost(curated=curated, pr_number=5, repo_owner="o", repo_name="r")
        assert {(run.ci_engine, run.run_id, run.run_attempt): run.billable_minutes for run in cost.by_run} == {
            (CIEngine.GITHUB_ACTIONS, 42, 1): 2.0,
            (CIEngine.DEPOT_CI, 42, 1): 1.0,
        }
        assert sum(run.billable_minutes for run in cost.by_run) == cost.billable_minutes == 3.0

    @staticmethod
    def _curated(cost_rows: list[tuple], merges_rows: list[tuple], *, jobs_synced: bool = True) -> mock.Mock:
        curated = mock.Mock()
        curated.job_cost_source.return_value = "(cost_source)" if jobs_synced else None
        curated.pr_source.return_value = "px_github_pull_requests"
        # query_cost_per_merge_series runs the cost scan first, then the merges scan.
        curated.run.side_effect = [_resp(cost_rows), _resp(merges_rows)]
        return curated

    def test_buckets_cost_per_merge_and_zero_fills(self) -> None:
        date_from = _dt("2026-06-01T00:00:00")
        date_to = _dt("2026-06-30T00:00:00")
        # Columns: bucket_start, billable_seconds, cost_sum, costed, unsettled, excluded.
        cost_rows = [
            (datetime(2026, 6, 2), 120.0, 0.016, 1, 0, 0),
            (datetime(2026, 6, 3), 60.0, 0.008, 1, 0, 0),
            (datetime(2026, 6, 6), 120.0, 0.016, 1, 0, 0),  # cost but no merges below
        ]
        merges_rows = [
            (datetime(2026, 6, 2), 4),
            (datetime(2026, 6, 3), 2),
            (datetime(2026, 6, 5), 3),  # merges but no cost above
        ]
        buckets = query_cost_per_merge_series(
            curated=self._curated(cost_rows, merges_rows), date_from=date_from, date_to=date_to, granularity="day"
        )

        assert len(buckets) == 30
        by_day = {bucket.bucket_start: bucket for bucket in buckets}

        # estimated_cost_usd and merges are per bucket, but the ratio covers the trailing 7 days.
        assert by_day[datetime(2026, 6, 2, tzinfo=UTC)].estimated_cost_usd == pytest.approx(0.016)
        assert by_day[datetime(2026, 6, 2, tzinfo=UTC)].merges == 4
        assert by_day[datetime(2026, 6, 2, tzinfo=UTC)].cost_per_merge_usd == pytest.approx(0.016 / 4)
        assert by_day[datetime(2026, 6, 3, tzinfo=UTC)].cost_per_merge_usd == pytest.approx((0.016 + 0.008) / 6)

        assert by_day[datetime(2026, 6, 5, tzinfo=UTC)].estimated_cost_usd is None
        assert by_day[datetime(2026, 6, 5, tzinfo=UTC)].merges == 3
        assert by_day[datetime(2026, 6, 5, tzinfo=UTC)].cost_per_merge_usd == pytest.approx((0.016 + 0.008) / 9)

        assert by_day[datetime(2026, 6, 6, tzinfo=UTC)].estimated_cost_usd == pytest.approx(0.016)
        assert by_day[datetime(2026, 6, 6, tzinfo=UTC)].merges == 0
        assert by_day[datetime(2026, 6, 6, tzinfo=UTC)].cost_per_merge_usd == pytest.approx((0.016 + 0.008 + 0.016) / 9)

        # The trailing window has moved past the last merge (Jun 5), so cost alone yields no ratio.
        assert by_day[datetime(2026, 6, 12, tzinfo=UTC)].cost_per_merge_usd is None

        # An empty bucket takes the ratio of its trailing window (Jun 4..10: Jun 6 cost, Jun 5 merges).
        empty = by_day[datetime(2026, 6, 10, tzinfo=UTC)]
        assert (empty.estimated_cost_usd, empty.merges) == (None, 0)
        assert empty.cost_per_merge_usd == pytest.approx(0.016 / 3)

        dead = by_day[datetime(2026, 6, 20, tzinfo=UTC)]
        assert (dead.estimated_cost_usd, dead.merges, dead.cost_per_merge_usd) == (None, 0, None)

    _TEAM_TZ = ZoneInfo("America/Los_Angeles")

    @parameterized.expand(
        [
            (
                "day_across_fall_back",
                "day",
                datetime(2026, 10, 31, tzinfo=_TEAM_TZ),
                datetime(2026, 11, 2, 12, tzinfo=_TEAM_TZ),
                [
                    (datetime(2026, 10, 31, tzinfo=_TEAM_TZ), datetime(2026, 10, 31, 7, tzinfo=UTC)),
                    (datetime(2026, 11, 1, tzinfo=_TEAM_TZ), datetime(2026, 11, 1, 7, tzinfo=UTC)),
                    (datetime(2026, 11, 2, tzinfo=_TEAM_TZ), datetime(2026, 11, 2, 8, tzinfo=UTC)),
                ],
            ),
            (
                "day_across_spring_forward",
                "day",
                datetime(2026, 3, 7, tzinfo=_TEAM_TZ),
                datetime(2026, 3, 9, 12, tzinfo=_TEAM_TZ),
                [
                    (datetime(2026, 3, 7, tzinfo=_TEAM_TZ), datetime(2026, 3, 7, 8, tzinfo=UTC)),
                    (datetime(2026, 3, 8, tzinfo=_TEAM_TZ), datetime(2026, 3, 8, 8, tzinfo=UTC)),
                    (datetime(2026, 3, 9, tzinfo=_TEAM_TZ), datetime(2026, 3, 9, 7, tzinfo=UTC)),
                ],
            ),
            (
                "hour_across_repeated_local_hour",
                "hour",
                datetime(2026, 11, 1, 0, tzinfo=_TEAM_TZ),
                datetime(2026, 11, 1, 2, 30, tzinfo=_TEAM_TZ),
                [
                    (datetime(2026, 11, 1, 0, tzinfo=_TEAM_TZ), datetime(2026, 11, 1, 7, tzinfo=UTC)),
                    (datetime(2026, 11, 1, 1, tzinfo=_TEAM_TZ), datetime(2026, 11, 1, 8, tzinfo=UTC)),
                    (datetime(2026, 11, 1, 1, fold=1, tzinfo=_TEAM_TZ), datetime(2026, 11, 1, 9, tzinfo=UTC)),
                    (datetime(2026, 11, 1, 2, tzinfo=_TEAM_TZ), datetime(2026, 11, 1, 10, tzinfo=UTC)),
                ],
            ),
            (
                "week_across_spring_forward",
                "week",
                datetime(2026, 3, 2, tzinfo=_TEAM_TZ),
                datetime(2026, 3, 10, tzinfo=_TEAM_TZ),
                [
                    (date(2026, 3, 2), datetime(2026, 3, 2, 8, tzinfo=UTC)),
                    (date(2026, 3, 9), datetime(2026, 3, 9, 7, tzinfo=UTC)),
                ],
            ),
        ]
    )
    def test_buckets_are_team_local_and_start_at_utc_instants(
        self,
        _name: str,
        granularity: Granularity,
        date_from: datetime,
        date_to: datetime,
        row_and_start: list[tuple[datetime | date, datetime]],
    ) -> None:
        merges_rows = [(row_bucket, 1) for row_bucket, _ in row_and_start]
        buckets = query_cost_per_merge_series(
            curated=self._curated([], merges_rows), date_from=date_from, date_to=date_to, granularity=granularity
        )

        assert [(bucket.bucket_start, bucket.merges) for bucket in buckets] == [
            (start, 1) for _, start in row_and_start
        ]

    def test_bucket_starts_advance_across_a_repeated_local_date(self) -> None:
        # Kwajalein moved from UTC+11 to UTC-12 during 1969-09-30, so that local date happened twice.
        zone = ZoneInfo("Pacific/Kwajalein")
        starts = Bucketing(
            date_from=datetime(1969, 9, 29, tzinfo=zone), date_to=datetime(1969, 10, 2, tzinfo=zone), granularity="day"
        ).starts()

        assert starts == sorted(set(starts))
        assert starts[-1] == datetime(1969, 10, 2, 12, tzinfo=UTC)

    def test_bucket_starts_keep_the_short_hour_of_a_half_hour_clock_change(self) -> None:
        # Lord Howe moves its clock forward 30 minutes, so local 02:00 to 03:00 lasts half an hour.
        zone = ZoneInfo("Australia/Lord_Howe")
        bucketing = Bucketing(
            date_from=datetime(2026, 10, 4, 1, tzinfo=zone),
            date_to=datetime(2026, 10, 4, 3, tzinfo=zone),
            granularity="hour",
        )

        assert bucketing.start_of(datetime(2026, 10, 4, 2, 45, tzinfo=zone)) in bucketing.starts()

    def test_empty_when_jobs_source_unsynced(self) -> None:
        curated = self._curated([], [], jobs_synced=False)
        buckets = query_cost_per_merge_series(
            curated=curated, date_from=_dt("2026-06-01T00:00:00"), date_to=_dt("2026-06-30T00:00:00"), granularity="day"
        )
        assert buckets == []
        curated.run.assert_not_called()


class TestWorkflowHealthWindowCap(BaseTest):
    @parameterized.expand(["2000-01-01", "-500d"])
    def test_rejects_windows_beyond_a_year(self, date_from: str) -> None:
        # build_workflow_health checks the window cap before it reads any data, so dummy table names are enough.
        curated = CuratedGitHubSource(team=self.team, tables=GitHubTables(pull_requests="pr", workflow_runs="wr"))
        with pytest.raises(ValueError, match="the maximum is 366"):
            build_workflow_health(curated=curated, date_from=date_from)


class TestDateGrammar(SimpleTestCase):
    team = Team(timezone="Europe/Madrid")

    @parameterized.expand(
        [
            ("-24h",),
            ("-7d",),
            ("7d",),
            ("-2w",),
            ("-3m",),
            ("-1q",),
            ("-1y",),
            ("-30M",),
            ("-45s",),
            ("dStart",),
            ("-1dStart",),
            ("-1wEnd",),
            ("mStart",),
            ("yStart",),
            ("2026-01-31",),
            ("2026-01-31T09:30:00",),
            ("2026-01-31T09:30:00Z",),
            ("2026-01-31T09:30:00+02:00",),
        ]
    )
    def test_accepts_iso_and_relative_dates(self, value: str) -> None:
        assert _parse_date(self.team, value, param="date_from").tzinfo is not None

    @parameterized.expand(
        [
            ("banana",),
            ("yesterday-ish",),
            ("all",),
            ("+7d",),
            ("-7D",),
            ("7 days",),
            ("2026-02-31",),
            ("-1x",),
            ("d",),
            ("-h",),
        ]
    )
    def test_rejects_anything_else_naming_the_parameter(self, value: str) -> None:
        with pytest.raises(ValueError, match=r"^date_to must be an ISO 8601 date"):
            _parse_date(self.team, value, param="date_to")

    def test_rejects_an_offset_past_the_datetime_range(self) -> None:
        with pytest.raises(ValueError, match=r"^date_from is out of range$"):
            _parse_date(self.team, "-999999999d", param="date_from")


class TestWorkflowEndpointsWarehouse(_EndpointsWarehouseMixin, BaseTest):
    def test_repo_overview_headlines_and_series_toggle(self) -> None:
        # The weekly digest reads with include_series=False, so that call must still carry every
        # headline number. Merged counts include bots, while the median excludes bots and drafts.

        # 180s, unlike the 120s merge-queue job, so the Depot CI slice cannot pass by reading the queue slice.
        depot_started, depot_completed = _ago_with_duration(2, 180)
        self._create_depot_table(
            [
                _depot_attempt_row(
                    ref="refs/heads/master",
                    sha="sha-depot",
                    workflow_name="CI",
                    workflow_status="finished",
                    workflow_created_at=depot_started,
                    workflow_started_at=depot_started,
                    workflow_finished_at=depot_completed,
                    job_key="ci.yml:lint",
                    attempt_status="finished",
                    attempt_started_at=depot_started,
                    attempt_finished_at=depot_completed,
                )
            ]
        )
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [
                _pr_row(80, "alice", "closed", 0, _ago(10), merged_at=_ago(2), head_sha="sha80"),
                # A bot merge counts in merged_pr_count but stays out of the median.
                _pr_row(81, "dependabot[bot]", "closed", 0, _ago(4), merged_at=_ago(3), head_sha="sha81"),
                # Merged before both the window and the previous window.
                _pr_row(82, "alice", "closed", 0, _ago(120), merged_at=_ago(90), head_sha="sha82"),
                # The two revert title shapes. Each PR opens 8 days before it merges, like PR 80, so
                # the open-to-merge median does not move.
                _pr_row(
                    83,
                    "alice",
                    "closed",
                    0,
                    _ago(10),
                    merged_at=_ago(2),
                    head_sha="sha83",
                    title='Revert "PR 80 (#80)"',
                ),
                _pr_row(
                    84,
                    "bob",
                    "closed",
                    0,
                    _ago(10),
                    merged_at=_ago(2),
                    head_sha="sha84",
                    title="revert(ci)!: drop the gate",
                ),
                # An unanchored title match would count this PR as a revert.
                _pr_row(
                    85,
                    "bob",
                    "closed",
                    0,
                    _ago(10),
                    merged_at=_ago(2),
                    head_sha="sha85",
                    title="fix: Revert-safe cache",
                ),
                # A revert merged in the previous window.
                _pr_row(86, "bob", "closed", 0, _ago(50), merged_at=_ago(45), head_sha="sha86", title="revert: PR 70"),
            ],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(9500, "CI", "sha80", "completed", "success", _ago(2), _ago(2), pr_number=80),
                _run_row(9501, "CI", "sha81", "completed", "success", _ago(2), _ago(2), pr_number=81, run_attempt=2),
                # The only merge-queue run, so its job is the whole queue slice.
                _run_row(
                    9502, "CI", "sha82q", "completed", "success", _ago(2), _ago(2), head_branch="trunk-merge/gr-1"
                ),
                _run_row(9503, "CI", "failed", "completed", "failure", _ago(2), _ago(2)),
                _run_row(9504, "CI", "skipped", "completed", "skipped", _ago(2), _ago(2)),
                _run_row(9505, "CI", "cancelled", "completed", "cancelled", _ago(2), _ago(2)),
                _run_row(9506, "CI", "action", "completed", "action_required", _ago(2), _ago(2)),
                _run_row(9507, "CI", "startup", "completed", "startup_failure", _ago(2), _ago(2)),
                _run_row(9508, "CI", "stale", "completed", "stale", _ago(2), _ago(2)),
                _run_row(9509, "CI", "neutral", "completed", "neutral", _ago(2), _ago(2)),
            ],
        )
        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                _job_row(95000, 9500, "build", "success", labels='["depot-ubuntu-22.04-4"]'),
                _job_row(95020, 9502, "build", "success", head_branch="trunk-merge/gr-1"),
            ],
        )

        with mock.patch.object(Database, "create_for", wraps=Database.create_for) as build_catalog:
            overview = api.get_repo_overview(team=self.team, include_series=False)
        assert build_catalog.call_count == 1  # one catalog for every query of the request
        assert overview.merged_pr_count == 5
        assert overview.merged_pr_count_prev == 1
        assert overview.reverting_pr_count == 2
        assert overview.revert_share == pytest.approx(2 / 5)
        assert overview.reverting_pr_count_prev == 1
        assert overview.revert_share_prev == pytest.approx(1.0)
        assert overview.median_open_to_merge_seconds == pytest.approx(8 * 86400)
        assert overview.run_count == 11
        assert overview.success_rate == pytest.approx(4 / 7)  # 4 successes of 7 conclusive runs
        assert overview.rerun_cycles == 1
        assert overview.billable_minutes == pytest.approx(7.0)  # two 120s jobs and one 180s Depot CI attempt
        # 4 min x $0.004 x 2 (4-core) on GitHub Actions, plus 180s x 2 vCPU x $0.00005 on the default Depot CI sandbox
        assert overview.estimated_cost_usd == pytest.approx(0.050)
        assert overview.cost_per_merge_usd == pytest.approx(0.050 / 5)
        assert overview.merge_queue_billable_minutes == pytest.approx(2.0)
        assert overview.merge_queue_billable_minutes_prev is None
        assert overview.depot_ci_billable_minutes == pytest.approx(3.0)
        assert overview.depot_ci_billable_minutes_prev is None
        # Issue events are not synced, so the value is unobserved, never zero.
        assert overview.median_ready_to_merge_seconds is None
        assert overview.cost_series == []
        assert overview.time_to_green_series == []
        assert overview.success_rate_series == []
        assert overview.open_to_merge_series == []
        assert overview.ready_to_merge_series == []
        assert overview.revert_share_series == []
        assert overview.cost_series_granularity == "day"
        assert overview.delivery_pipeline.merged_pr_count == 4  # the human merges: 80, 83, 84, 85
        # No gate runs are synced, so the gate legs are unobserved, never zero.
        assert all(leg.median_seconds is None for leg in overview.delivery_pipeline.stages)

        with_series = api.get_repo_overview(team=self.team)
        assert len(with_series.cost_series) > 0
        observed_pass_rates = [
            bucket.success_rate for bucket in with_series.success_rate_series if bucket.success_rate is not None
        ]
        assert observed_pass_rates == [pytest.approx(4 / 7)]
        # Oldest first: the bot's merge day (0 of 1), then the day 80 and the reverts landed (2 of 4).
        observed_revert_buckets = [
            (bucket.merged_pr_count, bucket.reverting_pr_count, bucket.revert_share)
            for bucket in with_series.revert_share_series
            if bucket.merged_pr_count > 0
        ]
        assert observed_revert_buckets == [(1, 0, 0.0), (4, 2, 0.5)]
        # A day with no merges is a gap, never a false 0% share.
        assert all(
            bucket.revert_share is None for bucket in with_series.revert_share_series if bucket.merged_pr_count == 0
        )

    def test_time_to_green_measures_push_rounds_not_runs(self) -> None:
        # Time to green is measured per push round. A per-run median would read this fixture as ~5 min.
        run_ids = count(9600)

        def _round(
            head_sha: str,
            *runs: tuple[str, str, str | None, int, int],
            days_ago: int = 1,
            pr_number: int | None = 90,
            branch: str | None = None,
        ) -> list[dict[str, Any]]:
            """One push round's runs, each ``(workflow, status, conclusion, start offset, duration)``
            in seconds from the round's anchor."""
            return [
                _run_row(
                    next(run_ids),
                    workflow,
                    head_sha,
                    status,
                    conclusion,
                    *_ago_offset_with_duration(days_ago, offset, duration),
                    pr_number=pr_number,
                    head_branch=branch or f"feat/{head_sha}",
                )
                for workflow, status, conclusion, offset, duration in runs
            ]

        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(90, "alice", "open", 0, _ago(5), head_sha="green1")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                # Lint flaked and re-ran green half an hour later, so the wall reaches the recovery
                # (2400s) rather than any one run's duration.
                *_round(
                    "green1",
                    ("CI", "completed", "success", 0, 600),
                    ("Lint", "completed", "failure", 0, 300),
                    ("Lint", "completed", "success", 1800, 600),
                ),
                # A skipped workflow holds nothing back, so this round is green at 300s.
                *_round("green2", ("CI", "completed", "success", 0, 300), ("Docs", "completed", "skipped", 0, 60)),
                # A bot workflow that skips on a review two hours later did no CI work, so this stays 300s.
                *_round("bot1", ("CI", "completed", "success", 0, 300), ("Bot", "completed", "skipped", 7200, 1)),
                # Only no-op runs: no CI work went green, so this round is not a sample.
                *_round("noop1", ("Labeler", "completed", "success", 0, 5), ("Docs", "completed", "skipped", 0, 1)),
                # Green at 900s, then a re-fire failed an hour later: a later failure can neither
                # stretch nor void a round that already went green.
                *_round("flip1", ("CI", "completed", "success", 0, 900), ("CI", "completed", "failure", 3600, 300)),
                # A pass in seconds still counts when the same workflow did real work on the push, so
                # the failed re-fire leaves this round green at 300s.
                *_round(
                    "quick1",
                    ("CI", "completed", "success", 0, 300),
                    ("Fast", "completed", "success", 0, 5),
                    ("Fast", "completed", "failure", 3600, 300),
                ),
                *_round("red1", ("CI", "completed", "success", 0, 300), ("Lint", "completed", "failure", 0, 300)),
                *_round("pend1", ("CI", "in_progress", None, 0, 0)),
                # Cancelled reaches no verdict, so this round never went green.
                *_round("canc1", ("CI", "completed", "success", 0, 300), ("Deploy", "completed", "cancelled", 0, 60)),
                # A fork push: one sibling lands unassociated, so the whole round drops. Without that
                # guard the attributed 60s run alone would read as a green round.
                *_round("fork1", ("Housekeeping", "completed", "success", 0, 60)),
                *_round("fork1", ("CI", "completed", "success", 0, 60), pr_number=None),
                # A green merge-queue gate round is CI the PR paid for, but not a push round.
                *_round("mq1", ("CI", "completed", "success", 0, 60), branch="trunk-merge/pr-96/abc", pr_number=None),
                # A known overstatement: a workflow that first fires two hours in (marking a draft
                # ready does this) adds the wait to the wall, because the push was not green until it
                # passed. The round has its own day so the other bucket's median is unaffected.
                *_round(
                    "late1",
                    ("CI", "completed", "success", 0, 300),
                    ("Ready only", "completed", "success", 7200, 300),
                    days_ago=2,
                ),
            ],
        )

        overview = api.get_repo_overview(team=self.team)
        observed = [b.p50_seconds for b in overview.time_to_green_series if b.p50_seconds is not None]
        # Oldest first: late1's own wall, then the median of the round walls {2400, 300, 300, 900, 300}.
        assert observed == [pytest.approx(7500.0), pytest.approx(300.0)]
        # The window aggregate pools every round the series shows: median over {300, 300, 300, 900, 2400, 7500}.
        assert overview.median_time_to_green_seconds == pytest.approx(600.0)
        assert overview.median_time_to_green_seconds_prev is None

    @parameterized.expand(
        [
            ("failed_gate_run", "failure", "cancelled", 0.5),
            ("cancelled_gate_run_with_failed_job", "cancelled", "failure", 0.5),
            ("cancelled_gate_run_without_failed_job", "cancelled", "cancelled", 0.0),
        ]
    )
    def test_repo_overview_merge_queue_landing_stats(
        self, _name: str, failed_attempt_conclusion: str, failed_attempt_job_conclusion: str, failed_gate_share: float
    ) -> None:
        gate_80_job = partial(
            _job_row, run_id=9701, started=_ago(4), completed=_ago(4), head_branch="trunk-merge/pr-80/eeee-bisection"
        )
        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                gate_80_job(1, name="Frontend Tests Pass", conclusion=failed_attempt_job_conclusion),
                gate_80_job(2, name="Backend Tests Pass", conclusion="cancelled"),
                _job_row(
                    3,
                    9703,
                    "Optional Check",
                    "failure",
                    started=_ago(4),
                    completed=_ago(4),
                    head_branch="trunk-merge/pr-81/cccc",
                ),
            ],
        )
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [
                _pr_row(80, "alice", "closed", 0, _ago(10), merged_at=_ago(2), head_sha="sha80"),
                _pr_row(81, "bob", "closed", 0, _ago(9), merged_at=_ago(3), head_sha="sha81"),
                _pr_row(82, "carol", "closed", 0, _ago(8), merged_at=_ago(4), head_sha="sha82"),
            ],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(
                    9701,
                    "CI",
                    "g80ab",
                    "completed",
                    failed_attempt_conclusion,
                    _ago(4),
                    _ago(4),
                    head_branch="trunk-merge/pr-80/eeee-bisection",
                    actor="trunk-io[bot]",
                ),
                _run_row(
                    9702,
                    "CI",
                    "g80b",
                    "completed",
                    "success",
                    _ago(3),
                    _ago(3),
                    head_branch="trunk-merge/pr-80/bbbb",
                    actor="trunk-io[bot]",
                ),
                _run_row(
                    9703,
                    "CI",
                    "g81",
                    "completed",
                    "success",
                    _ago(4),
                    _ago(4),
                    head_branch="trunk-merge/pr-81/cccc",
                    actor="trunk-io[bot]",
                ),
                # A contributor pushed this gate-shaped branch, so the actor check keeps PR 82 out.
                _run_row(
                    9704,
                    "CI",
                    "g82",
                    "completed",
                    "success",
                    _ago(5),
                    _ago(5),
                    head_branch="trunk-merge/pr-82/dddd",
                    actor="mallory",
                ),
            ],
        )

        overview = api.get_repo_overview(team=self.team, include_series=False)
        assert overview.merge_queue_merged_pr_count == 2
        assert overview.merge_queue_merged_pr_count_prev == 0
        # PR 80 took two attempts, because a bisection probe is an attempt of its own.
        assert overview.merge_queue_avg_attempts_per_merge == pytest.approx(1.5)
        assert overview.merge_queue_multi_attempt_merge_share == pytest.approx(0.5)
        assert overview.merge_queue_failed_gate_merge_share == pytest.approx(failed_gate_share)
        # PR 80: first gate at -4d, merged -2d (2 days); PR 81: -4d to -3d (1 day).
        assert overview.merge_queue_median_first_gate_to_merge_seconds == pytest.approx(1.5 * 86400)
        assert overview.merge_queue_p90_first_gate_to_merge_seconds == pytest.approx(1.9 * 86400)
        assert overview.merge_queue_p95_first_gate_to_merge_seconds == pytest.approx(1.95 * 86400)
        assert overview.merge_queue_p99_first_gate_to_merge_seconds == pytest.approx(1.99 * 86400)
        assert overview.merge_queue_median_first_gate_to_merge_seconds_prev is None
        # No Trunk source is connected, so the Trunk-recorded outcomes are unavailable, never zero.
        assert overview.merge_queue_trunk_available is False
        assert overview.merge_queue_failed_or_cancelled_share is None
        assert overview.merge_queue_skip_the_line_count is None

    def test_repo_overview_delivery_pipeline_legs(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [
                _pr_row(90, "alice", "closed", 0, _ago(10), merged_at=_ago(4), head_sha="sha90"),
                _pr_row(91, "bob", "closed", 0, _ago(9), merged_at=_ago(3), head_sha="sha91"),
                _pr_row(92, "carol", "closed", 0, _ago(8), merged_at=_ago(6), head_sha="sha92"),
            ],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(
                    9800,
                    "CI",
                    "g90",
                    "completed",
                    "success",
                    _ago(5),
                    _ago(5),
                    head_branch="trunk-merge/pr-90/aaaa",
                    actor="trunk-io[bot]",
                ),
                _run_row(
                    9801,
                    "CI",
                    "g91",
                    "completed",
                    "success",
                    _ago(4),
                    _ago(4),
                    head_branch="trunk-merge/pr-91/bbbb",
                    actor="trunk-io[bot]",
                ),
                # PR 92 merged at -6d, so this gate run at -2d is the queue bisecting a later failure.
                # It must add no leg, because the leg would be negative.
                _run_row(
                    9802,
                    "CI",
                    "g92",
                    "completed",
                    "success",
                    _ago(2),
                    _ago(2),
                    head_branch="trunk-merge/pr-92/cccc",
                    actor="trunk-io[bot]",
                ),
            ],
        )
        pipeline = api.get_repo_overview(team=self.team, include_series=False).delivery_pipeline
        assert pipeline.merged_pr_count == 3
        legs = {leg.stage: leg for leg in pipeline.stages}
        assert legs[DeliveryStage.OPEN_TO_GATE].pr_count == 2
        assert legs[DeliveryStage.OPEN_TO_GATE].median_seconds == pytest.approx(5 * 86400)
        assert legs[DeliveryStage.GATE_TO_MERGE].pr_count == 2
        assert legs[DeliveryStage.GATE_TO_MERGE].median_seconds == pytest.approx(86400)

    def test_repo_overview_trunk_queue_outcomes(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(80, "alice", "closed", 0, _ago(10), merged_at=_ago(2), head_sha="sha80")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [_run_row(9500, "CI", "sha80", "completed", "success", _ago(2), _ago(2), pr_number=80)],
        )
        trunk = create_trunk_source(self.team)
        self._create_table(
            "trunk_io_merge_queue_pull_requests",
            TRUNK_MERGE_QUEUE_COLUMNS,
            [
                _trunk_queue_row("q1", "merged", 80, _ago(2), skip_the_line=True),
                _trunk_queue_row("q2", "merged", 81, _ago(3)),
                _trunk_queue_row("q3", "merged", 82, _ago(4)),
                _trunk_queue_row("q4", "failed", 83, _ago(5)),
                _trunk_queue_row("q5", "cancelled", 84, _ago(6)),
                # An entry that is still testing has not concluded, so it enters no denominator.
                _trunk_queue_row("q6", "testing", 85, _ago(1)),
                # The previous window is [-60d, -30d).
                _trunk_queue_row("q7", "failed", 60, _ago(45)),
                _trunk_queue_row("q8", "merged", 61, _ago(44), skip_the_line=True),
            ],
            source=trunk,
            prefix="trunkprefix_",
            schema_name="MergeQueuePullRequests",
        )

        overview = api.get_repo_overview(team=self.team, include_series=False)
        assert overview.merge_queue_trunk_available is True
        assert overview.merge_queue_failed_or_cancelled_share == pytest.approx(0.4)
        assert overview.merge_queue_failed_or_cancelled_share_prev == pytest.approx(0.5)
        assert overview.merge_queue_skip_the_line_count == 1
        assert overview.merge_queue_skip_the_line_count_prev == 1

    def test_repo_overview_ready_to_merge_median_and_series(self) -> None:
        # The bot's merge day has no human value, so its series bucket must be None, not 0.
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [
                _pr_row(90, "alice", "closed", 0, _ago(10), merged_at=_ago(1), head_sha="sha90"),
                _pr_row(91, "dependabot[bot]", "closed", 0, _ago(6), merged_at=_ago(2), head_sha="sha91"),
            ],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [_run_row(9600, "CI", "sha90", "completed", "success", _ago(1), _ago(1), pr_number=90)],
        )
        self._create_table(
            "github_issue_events",
            ISSUE_EVENTS_COLUMNS,
            [
                _issue_event_row(6000, "ready_for_review", 90, _ago(4)),
                _issue_event_row(6001, "ready_for_review", 91, _ago(3)),
            ],
        )

        overview = api.get_repo_overview(team=self.team)
        day = 86400
        assert overview.median_open_to_merge_seconds == pytest.approx(9 * day)
        assert overview.median_ready_to_merge_seconds == pytest.approx(3 * day)
        assert overview.median_ready_to_merge_seconds_prev is None
        observed = [b.p50_seconds for b in overview.ready_to_merge_series if b.p50_seconds is not None]
        assert observed == [pytest.approx(3 * day)]
        assert overview.ready_to_merge_series_granularity == "day"

    def test_workflow_health_aggregates(self) -> None:
        self._seed()
        items = api.list_workflow_health(team=self.team, date_from="-30d")
        ci = next(item for item in items if item.workflow_name == "CI")
        assert ci.run_count == 2
        assert ci.success_rate == 0.5
        assert ci.last_failure_at is not None
        assert ci.billable_minutes is None  # no jobs source is seeded

        assert len(items) > 1
        scoped = api.list_workflow_health(team=self.team, date_from="-30d", workflow_name="CI")
        assert [item.workflow_name for item in scoped] == ["CI"]
        assert scoped[0].run_count == ci.run_count

    @parameterized.expand(
        [
            ("utc_day", "UTC", "-30d", True, None),
            ("half_hour_offset_day", "Asia/Kolkata", "-30d", True, None),
            ("half_hour_offset_hour", "Asia/Kolkata", "-36h", False, None),
            ("timezone_conversion_off", "Asia/Kolkata", "-30d", True, {"convertToProjectTimezone": False}),
        ]
    )
    def test_workflow_health_lists_every_workflow(
        self, _name: str, timezone_name: str, date_from: str, daily: bool, team_modifiers: dict[str, bool] | None
    ) -> None:
        self.team.timezone = timezone_name
        self.team.modifiers = team_modifiers
        self.team.save()
        # 20:00 UTC is already the next day in Asia/Kolkata, so a bucket cut in UTC lands on another day.
        now = _seed_now()
        ran_at = now.replace(hour=20, minute=0, second=0, microsecond=0)
        if ran_at > now - timedelta(hours=1):
            ran_at -= timedelta(days=1)
        started = ran_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(30, "alice", "open", 0, started, head_sha="sha30")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(7000 + index, f"Workflow {index:03d}", "sha30", "completed", "success", started, started)
                for index in range(101)
            ],
        )
        local_hour = ran_at.astimezone(ZoneInfo(timezone_name)).replace(minute=0)
        expected_bucket = (local_hour.replace(hour=0) if daily else local_hour).astimezone(UTC)

        items = api.list_workflow_health(team=self.team, date_from=date_from)

        assert sorted(item.workflow_name for item in items) == [f"Workflow {index:03d}" for index in range(101)]
        for item in items:
            assert [(bucket.bucket_start, bucket.run_count) for bucket in item.buckets if bucket.run_count] == [
                (expected_bucket, 1)
            ]

    def test_workflow_health_prev_window_survives_raw_scan_floor(self) -> None:
        # The previous-window query must floor its raw scan on prev_from. A floor on date_from would
        # drop the run at _ago(45), which is inside the previous window [-60d, -30d).
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(60, "alice", "open", 0, _ago(2), head_sha="sha60")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(6001, "CI", "sha60", "completed", "success", _ago(2), _ago(2), pr_number=60),
                _run_row(6002, "CI", "sha60p", "completed", "success", _ago(45), _ago(45), pr_number=60),
            ],
        )
        ci = next(i for i in api.list_workflow_health(team=self.team, date_from="-30d") if i.workflow_name == "CI")
        assert ci.success_rate == 1.0
        assert ci.success_rate_prev == 1.0

    def test_workflow_health_duration_percentiles_exclude_cancelled_failed_and_noop_runs(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(90, "alice", "open", 0, _ago(1), head_sha="sha90")],
        )
        # Every real success lasts 100s, so a leaked cancel (1s), failure (1000s) or no-op success (4s)
        # moves a percentile off 100.
        conclusions = [("success", 100)] * 2 + [("success", 4)] * 3 + [("cancelled", 1)] * 3 + [("failure", 1000)]
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(
                    9000 + index,
                    "CI",
                    f"{conclusion}-{index}",
                    "completed",
                    conclusion,
                    *_ago_with_duration(1, duration_seconds),
                    pr_number=90,
                    head_branch="feature/ci",
                )
                for index, (conclusion, duration_seconds) in enumerate(conclusions)
            ]
            # A workflow whose every run is fast has no real successes, so its percentiles fall back
            # to every successful run.
            + [
                _run_row(9100, "Guard", "guard-1", "completed", "success", *_ago_with_duration(1, 4)),
                _run_row(9101, "Guard", "guard-2", "completed", "success", *_ago_with_duration(2, 4)),
            ],
        )

        health = api.list_workflow_health(team=self.team, date_from="-30d")
        ci = next(item for item in health if item.workflow_name == "CI")

        assert ci.run_count == 9
        assert ci.success_rate == pytest.approx(5 / 6)
        assert ci.p50_seconds == pytest.approx(100)
        assert ci.p95_seconds == pytest.approx(100)

        guard = next(item for item in health if item.workflow_name == "Guard")
        assert guard.p50_seconds == pytest.approx(4)

    # No run is in two narrow scopes, and 9104 (off the default branch, no PR) is in none of them.
    _RUN_SCOPE_MATRIX = [
        (9101, "sha-pr", 91, "feature/pr", "alice"),
        (9102, "sha-master", None, "master", "alice"),
        (9103, "sha-master-pr", 91, "master", "alice"),
        (9104, "sha-branch", None, "feature/no-pr", "alice"),
        (9105, "sha-main-pr", 91, "main", "alice"),
        (9106, "sha-gate", None, "trunk-merge/pr-91/aaaa", "trunk-io[bot]"),
    ]

    def _seed_run_scope_matrix(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(91, "alice", "open", 0, _ago(1), head_sha="sha91")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(
                    run_id,
                    "CI",
                    sha,
                    "completed",
                    "success",
                    _ago(1),
                    _ago(1),
                    pr_number=pr,
                    head_branch=head,
                    actor=actor,
                )
                for run_id, sha, pr, head, actor in self._RUN_SCOPE_MATRIX
            ],
        )

    @parameterized.expand(
        [
            ("pull_request", 1),
            ("default_branch", 3),
            ("merge_queue", 1),
            ("all", 6),
        ]
    )
    def test_workflow_health_run_scopes_partition_the_run_population(self, scope: str, expected: int) -> None:
        self._seed_run_scope_matrix()

        ci = next(
            item
            for item in api.list_workflow_health(team=self.team, date_from="-30d", run_scope=scope)
            if item.workflow_name == "CI"
        )

        assert ci.run_count == expected
        # The gating count ignores the active scope, so the list can rank queue-gating workflows
        # under every scope.
        assert ci.merge_queue_run_count == 1

    @parameterized.expand(
        [
            ("pull_request", [9101]),
            ("default_branch", [9102, 9103, 9105]),
            ("merge_queue", [9106]),
            ("all", [9101, 9102, 9103, 9104, 9105, 9106]),
        ]
    )
    def test_workflow_runs_honor_run_scope(self, scope: str, expected_ids: list[int]) -> None:
        self._seed_run_scope_matrix()

        runs = api.list_workflow_runs(
            team=self.team,
            repo="PostHog/posthog",
            workflow_name="CI",
            date_from="-30d",
            run_scope=scope,
        )

        assert sorted(run.id for run in runs) == expected_ids

    def test_workflow_health_includes_cost_when_jobs_synced(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(80, "alice", "open", 0, _ago(1), head_sha="sha80")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [_run_row(9500, "CI", "sha80", "completed", "success", _ago(1), _ago(1))],
        )
        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [_job_row(95000, 9500, "build", "success", labels='["depot-ubuntu-22.04-4"]')],
        )
        ci = next(i for i in api.list_workflow_health(team=self.team, date_from="-30d") if i.workflow_name == "CI")
        # One 120s job on a 4-vCPU tier: 2 min x $0.004 x 2.
        assert ci.estimated_cost_usd == pytest.approx(0.016)
        assert ci.billable_minutes == pytest.approx(2.0)

    def test_workflow_runner_costs_breaks_down_by_tier(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(83, "alice", "open", 0, _ago(1), head_sha="sha83")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [_run_row(9600, "CI", "sha83", "completed", "success", _ago(1), _ago(1))],
        )
        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                _job_row(96000, 9600, "build", "success", labels='["depot-ubuntu-22.04-16"]'),
                _job_row(96001, 9600, "test", "success", labels='["depot-ubuntu-22.04-4"]'),
                _job_row(96002, 9600, "e2e", "success", labels='["ubuntu-latest"]'),
            ],
        )
        costs = api.get_workflow_runner_costs(team=self.team, repo="PostHog/posthog", workflow_name="CI")
        by_label = {c.runner_label: c for c in costs}
        assert by_label["16-core"].provider == "self_hosted"
        assert by_label["16-core"].estimated_cost_usd is not None and by_label["16-core"].estimated_cost_usd > 0
        github_hosted = next(c for c in costs if c.provider == "github_hosted")
        assert github_hosted.estimated_cost_usd is None

    def test_workflow_health_daily_failures_exclude_non_failures(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(30, "alice", "open", 0, _ago(1), head_sha="sha30")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(6001, "CI", "sha-a", "completed", "success", _ago(1), _ago(1)),
                _run_row(6002, "CI", "sha-b", "completed", "failure", _ago(1), _ago(1)),
                _run_row(6003, "CI", "sha-c", "completed", "timed_out", _ago(1), _ago(1)),
                _run_row(6004, "CI", "sha-d", "completed", "skipped", _ago(1), _ago(1)),
                _run_row(6005, "CI", "sha-e", "completed", "cancelled", _ago(1), _ago(1)),
                _run_row(6006, "CI", "sha-f", "completed", "action_required", _ago(1), _ago(1)),
                _run_row(6007, "CI", "sha-g", "completed", "startup_failure", _ago(1), _ago(1)),
                _run_row(6008, "CI", "sha-h", "completed", "stale", _ago(1), _ago(1)),
                _run_row(6009, "CI", "sha-i", "completed", "neutral", _ago(1), _ago(1)),
            ],
        )
        ci = next(i for i in api.list_workflow_health(team=self.team, date_from="-30d") if i.workflow_name == "CI")
        bucket = next(entry for entry in ci.buckets if entry.run_count > 0)
        # Runs that reached no verdict count as completed but stay out of the pass-rate denominator.
        assert (bucket.completed, bucket.successes, bucket.failures) == (9, 1, 4)
        assert ci.success_rate == pytest.approx(1 / 5)

    @parameterized.expand(["timed_out", "startup_failure", "stale"])
    def test_workflow_health_last_failure_includes_decisive_conclusion(self, conclusion: str) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(31, "alice", "open", 0, _ago(1), head_sha="sha31")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(6101, "CI", "sha-g", "completed", "success", _ago(2), _ago(2)),
                _run_row(6102, "CI", "sha-h", "completed", conclusion, _ago(1), _ago(1)),
            ],
        )
        ci = next(i for i in api.list_workflow_health(team=self.team, date_from="-30d") if i.workflow_name == "CI")
        assert ci.last_failure_at is not None
        assert ci.latest_run_failed is True
        assert ci.latest_run_conclusion == conclusion

    @parameterized.expand(
        [
            ("table_with_identity_columns", WORKFLOW_RUNS_COLUMNS, 4242, "pull_request"),
            (
                "table_synced_before_them",
                {key: value for key, value in WORKFLOW_RUNS_COLUMNS.items() if key not in ("workflow_id", "event")},
                None,
                None,
            ),
        ]
    )
    def test_workflow_run_detail_by_id(
        self, _name: str, run_columns: dict[str, dict[str, str]], workflow_id: int | None, event: str | None
    ) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(42, "alice", "open", 0, _ago(1), head_sha="sha42")],
        )
        self._create_table(
            "github_workflow_runs",
            run_columns,
            [
                _run_row(
                    7777,
                    "CI",
                    "sha42",
                    "completed",
                    "failure",
                    _ago(2),
                    _ago(2),
                    head_branch="master",
                    pr_number=42,
                    workflow_id=4242,
                    event="pull_request",
                ),
                _run_row(
                    7777,
                    "CI",
                    "sha42",
                    "completed",
                    "success",
                    _ago(1),
                    _ago(1),
                    head_branch="master",
                    pr_number=42,
                    run_attempt=2,
                    workflow_id=4242,
                    event="pull_request",
                ),
            ],
        )
        run = api.get_workflow_run(team=self.team, run_id=7777)
        assert run is not None
        assert (run.workflow_id, run.event) == (workflow_id, event)
        assert run.id == 7777
        assert run.workflow_name == "CI"
        assert run.run_attempt == 2  # a re-run shares the run id, and the latest attempt wins
        assert run.conclusion == "success"
        assert run.status == "completed"
        assert run.head_branch == "master"
        assert run.pr_number == 42
        assert run.repo.owner == "PostHog" and run.repo.name == "posthog"
        assert run.duration_seconds is not None

        with pytest.raises(NotFoundError):
            api.get_workflow_run(team=self.team, run_id=99999)

    def test_workflow_run_list_scoped_to_workflow(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(50, "alice", "open", 0, _ago(1), head_sha="sha50")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(8001, "CI", "sha-a", "completed", "success", _ago(3), _ago(3)),
                _run_row(8002, "CI", "sha-b", "completed", "failure", _ago(1), _ago(1)),
                _run_row(8003, "Deploy", "sha-c", "completed", "success", _ago(2), _ago(2)),
                # Older than the default -30d window.
                _run_row(8004, "CI", "sha-d", "completed", "success", _ago(60), _ago(60)),
            ],
        )
        ci_runs = api.list_workflow_runs(team=self.team, repo="PostHog/posthog", workflow_name="CI")
        assert [r.id for r in ci_runs] == [8002, 8001]
        assert all(r.workflow_name == "CI" for r in ci_runs)

        wide = api.list_workflow_runs(team=self.team, repo="PostHog/posthog", workflow_name="CI", date_from="-90d")
        assert [r.id for r in wide] == [8002, 8001, 8004]

        assert api.list_workflow_runs(team=self.team, repo="PostHog/posthog", workflow_name="Nope") == []

    def test_workflow_run_activity_projects_and_windows(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(80, "alice", "open", 0, _ago(1), head_sha="sha80")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                # A fast failure is a real result (a broken config fails in seconds), so it is not a no-op.
                _run_row(
                    8101,
                    "CI",
                    "sha-a",
                    "completed",
                    "failure",
                    *_ago_with_duration(2, 4),
                    pr_number=80,
                    head_branch="feat",
                ),
                _run_row(8102, "CI", "sha-b", "completed", "success", *_ago_with_duration(1, 300)),
                _run_row(8103, "Deploy", "sha-c", "completed", "success", *_ago_with_duration(1, 300)),
                # Older than the default -30d window.
                _run_row(8104, "CI", "sha-d", "completed", "success", *_ago_with_duration(60, 120)),
                # A no-op run: it succeeded in seconds, so the chart hides it.
                _run_row(8105, "CI", "sha-e", "completed", "success", *_ago_with_duration(1, 4)),
                _run_row(8106, "CI", "sha-f", "in_progress", None, _ago(3), _ago(3)),
                # A fast run whose conclusion is NULL (a conclusion can arrive after the sync) is
                # undecided, so it must stay. A no-op flag that is not NULL-safe would drop it.
                _run_row(8107, "CI", "sha-g", "completed", None, *_ago_with_duration(4, 4)),
                # Every run of this workflow finishes in seconds. Duration cannot tell it from a
                # no-op, so with no real runs to show the filter must not apply.
                _run_row(8110, "Guard", "sha-h", "completed", "success", *_ago_with_duration(2, 3)),
                _run_row(8111, "Guard", "sha-i", "completed", "success", *_ago_with_duration(1, 4)),
                # The in-flight run has no duration to plot, so hiding the no-op would leave the
                # scatter under its 2-point minimum. The fallback must count runs with a duration.
                _run_row(8120, "Sparse", "sha-j", "completed", "success", *_ago_with_duration(3, 300)),
                _run_row(8121, "Sparse", "sha-k", "in_progress", None, _ago(2), _ago(2)),
                _run_row(8122, "Sparse", "sha-l", "completed", "success", *_ago_with_duration(1, 4)),
            ],
        )
        activity = api.get_workflow_run_activity(team=self.team, repo="PostHog/posthog", workflow_name="CI")
        assert [p.run_id for p in activity.points] == [8102, 8101, 8106, 8107]
        assert activity.truncated is False
        assert activity.limit == 2000
        newest, failed, in_flight, undecided = activity.points
        assert (newest.run_id, newest.conclusion, newest.pr_number) == (8102, "success", 0)
        assert (failed.conclusion, failed.head_branch, failed.pr_number) == ("failure", "feat", 80)
        assert (in_flight.conclusion, in_flight.duration_seconds) == (None, None)
        assert (undecided.conclusion, undecided.duration_seconds) == (None, 4)
        assert all(p.run_started_at is not None for p in activity.points)

        wide = api.get_workflow_run_activity(
            team=self.team, repo="PostHog/posthog", workflow_name="CI", date_from="-90d"
        )
        assert [p.run_id for p in wide.points] == [8102, 8101, 8106, 8107, 8104]

        guard = api.get_workflow_run_activity(team=self.team, repo="PostHog/posthog", workflow_name="Guard")
        assert [p.run_id for p in guard.points] == [8111, 8110]

        sparse = api.get_workflow_run_activity(team=self.team, repo="PostHog/posthog", workflow_name="Sparse")
        assert [p.run_id for p in sparse.points] == [8122, 8121, 8120]

    def test_repo_run_activity_collapses_workflows_per_commit(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(95, "alice", "open", 0, _ago(1), head_sha="sha95")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                # Commit A: both workflows passed.
                _run_row(9601, "CI", "sha-a", "completed", "success", _ago(3), _ago(2), head_branch="main"),
                _run_row(9602, "Deploy", "sha-a", "completed", "success", _ago(3), _ago(1), head_branch="main"),
                # Commit B: one failed workflow makes the commit red.
                _run_row(9603, "CI", "sha-b", "completed", "failure", _ago(2), _ago(2), head_branch="main"),
                _run_row(9604, "Deploy", "sha-b", "completed", "success", _ago(2), _ago(2), head_branch="main"),
                # Commit C: one workflow is still running, so the commit has no verdict or duration.
                _run_row(9605, "CI", "sha-c", "completed", "success", _ago(1), _ago(1), head_branch="main"),
                _run_row(9606, "Deploy", "sha-c", "in_progress", None, _ago(1), _ago(0), head_branch="main"),
                # Commit F: a run with no update for a day stopped reporting, so it holds nothing open.
                _run_row(9609, "CI", "sha-f", "completed", "success", _ago(5), _ago(4), head_branch="main"),
                _run_row(9610, "Deploy", "sha-f", "in_progress", None, _ago(5), _ago(5), head_branch="main"),
                _run_row(9611, "CI", "sha-g", "completed", "success", _ago(8), _ago(8), head_branch="main"),
                _run_row(9612, "CI", "sha-g", "in_progress", None, _ago(7), _ago(7), head_branch="main"),
                _run_row(9613, "CI", "sha-h", "completed", "success", _ago(10), _ago(10), head_branch="main"),
                _run_row(9614, "CI", "sha-h", "completed", "success", _ago(9), None, head_branch="main"),
                _run_row(9615, "Deploy", "sha-h", "completed", "success", _ago(9), _ago(9), head_branch="main"),
                # A PR-branch commit and a commit outside the window.
                _run_row(9607, "CI", "sha-d", "completed", "failure", _ago(1), _ago(1), head_branch="feat"),
                _run_row(9608, "CI", "sha-e", "completed", "success", _ago(60), _ago(60), head_branch="main"),
            ],
        )
        activity = api.get_repo_run_activity(team=self.team)
        by_started = sorted(activity.points, key=lambda p: p.run_started_at)
        assert len(activity.points) == 6
        commit_h, commit_g, commit_f, commit_a, commit_b, commit_c = by_started
        assert commit_g.conclusion == "neutral"
        assert (commit_h.conclusion, commit_h.duration_seconds) == ("success", None)
        assert commit_f.conclusion == "success"
        assert commit_f.duration_seconds is not None
        assert commit_a.conclusion == "success"
        assert commit_a.duration_seconds is not None and commit_a.duration_seconds > 0
        assert commit_b.conclusion == "failure"
        assert commit_c.conclusion is None
        assert commit_c.duration_seconds is None
        assert all(p.pr_number == 0 for p in activity.points)

    def test_workflow_detail_branch_filter(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(90, "alice", "open", 0, _ago(1), head_sha="sha90")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(8501, "CI", "sha-m1", "completed", "success", *_ago_with_duration(2, 60), head_branch="main"),
                _run_row(8502, "CI", "sha-m2", "completed", "failure", *_ago_with_duration(1, 60), head_branch="main"),
                _run_row(
                    8503, "CI", "sha-r1", "completed", "success", *_ago_with_duration(1, 60), head_branch="release"
                ),
            ],
        )
        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                _job_row(85010, 8501, "build", "success", labels='["depot-ubuntu-22.04-4"]'),
                _job_row(85020, 8502, "build", "success", labels='["depot-ubuntu-22.04-4"]'),
                _job_row(85030, 8503, "build", "success", labels='["depot-ubuntu-22.04-4"]'),
            ],
        )
        repo, workflow = "PostHog/posthog", "CI"

        all_runs = api.list_workflow_runs(team=self.team, repo=repo, workflow_name=workflow)
        assert {r.id for r in all_runs} == {8501, 8502, 8503}
        main_runs = api.list_workflow_runs(team=self.team, repo=repo, workflow_name=workflow, branch="main")
        assert {r.id for r in main_runs} == {8501, 8502}
        # A blank branch means no filter, not a literal match on ''.
        assert len(api.list_workflow_runs(team=self.team, repo=repo, workflow_name=workflow, branch="  ")) == 3
        assert api.list_workflow_runs(team=self.team, repo=repo, workflow_name=workflow, branch="nope") == []

        all_jobs = sum(
            c.job_count for c in api.get_workflow_runner_costs(team=self.team, repo=repo, workflow_name=workflow)
        )
        main_jobs = sum(
            c.job_count
            for c in api.get_workflow_runner_costs(team=self.team, repo=repo, workflow_name=workflow, branch="main")
        )
        assert (all_jobs, main_jobs) == (3, 2)

        default_branch_jobs = sum(
            c.job_count
            for c in api.get_workflow_runner_costs(
                team=self.team, repo=repo, workflow_name=workflow, run_scope="default_branch"
            )
        )
        assert default_branch_jobs == 2
        aggregates = api.list_job_aggregates(team=self.team, workflow_name=workflow, run_scope="default_branch")
        assert [(a.job_name, a.job_count) for a in aggregates] == [("build", 2)]

        all_activity = api.get_workflow_run_activity(team=self.team, repo=repo, workflow_name=workflow)
        assert {p.run_id for p in all_activity.points} == {8501, 8502, 8503}
        main_activity = api.get_workflow_run_activity(team=self.team, repo=repo, workflow_name=workflow, branch="main")
        assert {p.run_id for p in main_activity.points} == {8501, 8502}

    @parameterized.expand(
        [
            ("job_not_rerun_in_the_latest_attempt", 1000, None, 1, 120.0, [201]),
            ("job_rerun_in_the_latest_attempt", 1001, None, 1, 40.0, [201]),
            ("job_no_default_branch_run_ran", 1002, None, 0, None, []),
            ("job_skipped_in_the_selected_run", 1003, "not_executed", 0, None, []),
        ]
    )
    def test_ci_timing_context_samples_only_default_branch_runs_of_the_workflow(
        self,
        _name: str,
        job_id: int,
        unavailable_reason: str | None,
        sample_count: int,
        average_seconds: float | None,
        recent_run_ids: list[int],
    ) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(70, "alice", "open", 0, _ago(1), head_sha="sha70", default_branch="master")],
        )

        def run(
            run_id: int,
            *,
            head_branch: str = "master",
            workflow_id: int = 11,
            event: str = "push",
            run_attempt: int = 1,
        ) -> dict:
            return _run_row(
                run_id,
                "CI",
                f"sha{run_id}",
                "completed",
                "success",
                _ago(1),
                _ago(1),
                head_branch=head_branch,
                workflow_id=workflow_id,
                event=event,
                run_attempt=run_attempt,
            )

        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                run(100, head_branch="feature", event="pull_request"),
                run(201, run_attempt=2),
                # A fork pull request whose branch is named like the default branch.
                run(202, event="pull_request_target"),
                # Another workflow that has the same display name.
                run(203, workflow_id=22),
            ],
        )

        def job(
            job_id: int, run_id: int, name: str, seconds: int, *, conclusion: str = "success", run_attempt: int = 1
        ) -> dict:
            started, completed = _ago_with_duration(1, seconds)
            return _job_row(
                job_id, run_id, name, conclusion, started=started, completed=completed, run_attempt=run_attempt
            )

        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                job(1000, 100, "build", 300),
                job(1001, 100, "lint", 30),
                job(1002, 100, "docs", 30),
                job(1003, 100, "deploy", 0, conclusion="skipped"),
                job(2010, 201, "build", 120),
                job(2011, 201, "lint", 50, conclusion="failure"),
                # The second attempt re-ran lint only, and GitHub lists build under it again.
                job(2012, 201, "build", 120, run_attempt=2),
                job(2013, 201, "lint", 40, run_attempt=2),
                job(2020, 202, "build", 600),
                job(2030, 203, "build", 900),
            ],
        )

        def read() -> CITimingContext:
            return api.get_ci_timing_context(
                team=self.team,
                repo="PostHog/posthog",
                ci_engine=CIEngine.GITHUB_ACTIONS,
                run_id=100,
                run_attempt=1,
                kind=CITimingKind.JOB,
                job_ids=[job_id],
            )

        context = read()

        assert (context.identity, context.unavailable_reason) == ("workflow_id", unavailable_reason)
        assert (context.sample_count, context.average_seconds) == (sample_count, average_seconds)
        assert [sample.run_id for sample in context.recent] == recent_run_ids
        if unavailable_reason is None:
            assert (context.default_branch, context.runs_scanned, context.sampled) == ("master", 1, False)
        assert read() == context
        assert all(isinstance(sample, CITimingSample) for sample in read().recent)

    def test_workflow_jobs_optional_and_costed(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(60, "alice", "open", 0, _ago(1), head_sha="sha60")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [_run_row(9100, "CI", "sha60", "completed", "failure", _ago(1), _ago(1))],
        )
        # The jobs table is optional, so a team without it gets an empty list, not an error.
        assert api.list_workflow_jobs(team=self.team, run_id=9100) == []

        unfinished_step = {
            "number": 2,
            "name": "Run tests",
            "status": "in_progress",
            "conclusion": None,
            "started_at": "2026-01-05T10:00:30Z",
            "completed_at": None,
        }
        finished_step = {
            "number": 1,
            "name": "Set up job",
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-01-05T10:00:00Z",
            "completed_at": "2026-01-05T10:00:30Z",
        }
        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                _job_row(
                    91000,
                    9100,
                    "build",
                    "success",
                    labels='["depot-ubuntu-22.04-16"]',
                    steps=json.dumps([unfinished_step, "not a step", finished_step]),
                ),
                _job_row(91001, 9100, "e2e", "failure", labels='["ubuntu-latest"]', steps="not json"),
            ],
        )
        jobs = api.list_workflow_jobs(team=self.team, run_id=9100)
        assert {j.name for j in jobs} == {"build", "e2e"}
        build = next(j for j in jobs if j.name == "build")
        assert build.runner_provider == "self_hosted" and build.runner_label == "16-core"
        assert build.estimated_cost_usd is not None
        set_up, run_tests = build.steps
        assert (set_up.number, set_up.name, set_up.conclusion) == (1, "Set up job", "success")
        assert set_up.started_at == datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
        assert set_up.duration_seconds == 30
        assert (run_tests.status, run_tests.conclusion) == ("in_progress", None)
        assert (run_tests.completed_at, run_tests.duration_seconds) == (None, None)
        e2e = next(j for j in jobs if j.name == "e2e")
        assert e2e.runner_provider == "github_hosted" and e2e.estimated_cost_usd is None
        assert e2e.steps == []
        with pytest.raises(NotFoundError):
            api.list_workflow_jobs(team=self.team, run_id=99999)

    def test_job_aggregates_branch_filter_matches_depot_jobs_through_their_run(self) -> None:
        started, completed = _ago_with_duration(1, 120)
        self._create_depot_table(
            [
                _depot_attempt_row(
                    run_id="0000000020",
                    ref="refs/pull/65/merge",
                    head_sha="sha65",
                    workflow_name="CI",
                    workflow_status="finished",
                    workflow_created_at=started,
                    workflow_started_at=started,
                    workflow_finished_at=completed,
                    job_key="ci.yml:lint",
                    attempt_status="finished",
                    attempt_started_at=started,
                    attempt_finished_at=completed,
                )
            ]
        )
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(65, "alice", "open", 0, _ago(1), head_sha="sha65", head_ref="feature/depot")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [_run_row(60, "CI", "sha-main", "completed", "success", _ago(1), _ago(1), head_branch="main")],
        )
        self._create_table("github_workflow_jobs", WORKFLOW_JOBS_COLUMNS, [_job_row(98000, 60, "build", "success")])

        aggregates = api.list_job_aggregates(team=self.team, workflow_name="CI", branch="feature/depot")

        assert [aggregate.job_name for aggregate in aggregates] == ["ci.yml:lint"]

    @parameterized.expand(
        [("recovery", "finished", 1, 1), ("failure", "failed", 1, 2), ("duplicate_rows", "failed", 3, None)]
    )
    def test_colliding_engine_ids_do_not_pair_recovery_or_reduce_run_counts(
        self, _name: str, depot_status: str, copies: int, master_failure_runs: int | None
    ) -> None:
        started, completed = _ago_with_duration(1, 120)
        self._create_depot_table(
            [
                _depot_attempt_row(
                    run_id="0000000020",
                    ref="refs/heads/master",
                    head_sha="same-sha",
                    workflow_name="CI",
                    workflow_status=depot_status,
                    workflow_created_at=started,
                    workflow_started_at=started,
                    workflow_finished_at=completed,
                    job_key="ci.yml:build",
                    job_display_name="build",
                    attempt=2,
                    attempt_status=depot_status,
                    attempt_started_at=started,
                    attempt_finished_at=completed,
                )
            ]
        )
        self._create_table("github_pull_requests", PULL_REQUESTS_COLUMNS, [_pr_row(65, "alice", "open", 0, _ago(1))])
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(
                    60,
                    "CI",
                    "same-sha",
                    "completed",
                    "failure",
                    started,
                    completed,
                    head_branch="master",
                    run_attempt=3,
                )
                for _ in range(copies)
            ],
        )
        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                _job_row(
                    600,
                    60,
                    "build",
                    "failure",
                    started=started,
                    completed=completed,
                    head_branch="master",
                    head_sha="same-sha",
                    run_attempt=3,
                )
            ],
        )

        if master_failure_runs is not None:
            assert (
                query_workflow_flakiness(curated=CuratedGitHubSource.for_team(self.team), date_from=_dt(_ago(2))) == []
            )
            [build] = api.list_job_aggregates(team=self.team, workflow_name="CI")
            assert (build.job_count, build.runs_in, build.run_share) == (2, 2, 1.0)
            [failure] = api.list_master_failures(team=self.team, branch="master", date_from="-2d")
            assert failure.run_count == master_failure_runs
        for read in (api.get_workflow_run, api.list_workflow_jobs, api.get_run_failure_logs):
            with pytest.raises(ValueError, match="Ambiguous run_id"):
                read(team=self.team, run_id=60)
        for engine in CIEngine:
            run = api.get_workflow_run(team=self.team, run_id=60, ci_engine=engine)
            assert run is not None and run.ci_engine == engine
            jobs = api.list_workflow_jobs(team=self.team, run_id=60, ci_engine=engine)
            assert jobs and {job.ci_engine for job in jobs} == {engine}
            assert all(job.native_attempt_id and job.native_workflow_run_id for job in jobs)
            assert all(job.steps == [] for job in jobs)
            expected_cost = {CIEngine.GITHUB_ACTIONS: 0.016, CIEngine.DEPOT_CI: 0.012}[engine]
            assert all(job.estimated_cost_usd == pytest.approx(expected_cost) for job in jobs)

    def test_job_aggregates_rate_and_queue_time_use_verdicts(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(64, "alice", "open", 0, _ago(1), head_sha="sha64")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [_run_row(9700, "CI", "sha64", "completed", "failure", _ago(1), _ago(1), pr_number=64)],
        )
        started, completed = _ago_with_duration(1, 120)

        def queued_for(seconds: int) -> str:
            return _ago_offset_with_duration(1, -seconds, 0)[0]

        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                {
                    **_job_row(97000, 9700, "build (1/4)", "success", started=started, completed=completed),
                    "created_at": queued_for(60),
                },
                {
                    **_job_row(97001, 9700, "build (2/4)", "failure", started=started, completed=completed),
                    "created_at": queued_for(120),
                },
                {
                    **_job_row(97002, 9700, "build (3/4)", "cancelled", started=started, completed=completed),
                    "created_at": queued_for(180),
                },
                # GitHub stamps a skipped job with started_at = created_at, so it has no queue time.
                _job_row(97003, 9700, "build (4/4)", "skipped", started=started, completed=started),
            ],
        )
        [build] = api.list_job_aggregates(team=self.team, workflow_name="CI")
        assert (build.job_name, build.job_count) == ("build", 4)
        assert build.failure_rate == 0.5  # one failure over the two jobs with a verdict
        assert build.queue_p50_seconds == 120  # the skipped job's zero-second queue is not a sample

    def test_workflow_run_detail_handles_null_timestamps(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(63, "alice", "open", 0, _ago(1), head_sha="sha63")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            # A queued run lands with empty timestamps.
            [_run_row(9300, "CI", "sha63", "queued", None, "", "", pr_number=63)],
        )
        run = api.get_workflow_run(team=self.team, run_id=9300)
        assert run is not None
        assert run.run_started_at is None and run.updated_at is None
        assert run.status == "queued" and run.conclusion is None
        runs = api.list_pr_runs(team=self.team, pr_number=63, repo="PostHog/posthog")
        assert [r.id for r in runs] == [9300]

    def test_workflow_jobs_scoped_to_attempt(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(62, "alice", "open", 0, _ago(1), head_sha="sha62")],
        )
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [_run_row(9200, "CI", "sha62", "completed", "success", _ago(1), _ago(1), run_attempt=2)],
        )
        self._create_table(
            "github_workflow_jobs",
            WORKFLOW_JOBS_COLUMNS,
            [
                _job_row(92000, 9200, "build", "failure", run_attempt=1),
                _job_row(92001, 9200, "test", "failure", run_attempt=1),
                _job_row(92002, 9200, "build", "success", run_attempt=2),
            ],
        )
        # Without run_attempt the read returns the latest attempt only.
        latest = api.list_workflow_jobs(team=self.team, run_id=9200)
        assert {j.id for j in latest} == {92002}
        assert latest[0].conclusion == "success"
        first = api.list_workflow_jobs(team=self.team, run_id=9200, run_attempt=1)
        assert {j.id for j in first} == {92000, 92001}

    def test_workflow_health_branch_filter(self) -> None:
        self._create_table(
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(20, "alice", "open", 0, _ago(1), head_sha="sha20")],
        )
        fork_at, _ = _ago_offset_with_duration(1, 3600, 0)
        self._create_table(
            "github_workflow_runs",
            WORKFLOW_RUNS_COLUMNS,
            [
                _run_row(5001, "CI", "sha-m1", "completed", "success", _ago(2), _ago(2), head_branch="main"),
                _run_row(5002, "CI", "sha-m2", "completed", "failure", _ago(1), _ago(1), head_branch="main"),
                _run_row(5003, "CI", "sha-f1", "completed", "success", _ago(1), _ago(1), head_branch="feature/x"),
                _run_row(5004, "CI", "sha-m3", "completed", "success", _ago(3), _ago(3), event="push"),
                _run_row(5005, "CI", "sha-m4", "completed", "success", _ago(4), _ago(4), event="schedule"),
                _run_row(5006, "CI", "sha-k1", "completed", "action_required", fork_at, fork_at, event="pull_request"),
                _run_row(5007, "CI", "sha-k2", "completed", "success", fork_at, fork_at, event="pull_request_target"),
            ],
        )
        assert (
            next(
                i for i in api.list_workflow_health(team=self.team, date_from="-30d") if i.workflow_name == "CI"
            ).run_count
            == 7
        )

        for run_scope, branch in (("all", "main"), ("default_branch", None)):
            main_only = next(
                i
                for i in api.list_workflow_health(team=self.team, date_from="-30d", branch=branch, run_scope=run_scope)
                if i.workflow_name == "CI"
            )
            assert (main_only.run_count, main_only.success_rate) == (4, 0.75)
            assert (main_only.latest_run_id, main_only.latest_run_conclusion) == (5002, "failure")

        # A blank branch means no filter, not a literal match on ''.
        assert (
            next(
                i
                for i in api.list_workflow_health(team=self.team, date_from="-30d", branch="  ")
                if i.workflow_name == "CI"
            ).run_count
            == 7
        )

        assert api.list_workflow_health(team=self.team, date_from="-30d", branch="nope") == []
