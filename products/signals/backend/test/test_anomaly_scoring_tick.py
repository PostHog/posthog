import json
import uuid
import asyncio
import hashlib
import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

import numpy as np
from parameterized import parameterized
from rest_framework.exceptions import ValidationError
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.schema import IntervalType, LLMDetectorModel

from posthog.hogql.errors import QueryError, ResolutionError, TableAccessDeniedError

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.execute import KillSwitchLevel
from posthog.errors import CHQueryErrorTooManyBytes
from posthog.exceptions import (
    ClickHouseAtCapacity,
    ClickHouseClusterMemoryLimitExceeded,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.models import Organization, Team, User
from posthog.tasks.alerts.detectors.base import ARTIFACT_SCHEMA_VERSION

from products.alerts.backend.facade.lazy_judge import LazyAndEnsemble
from products.alerts.backend.facade.testing import fake_judge_model
from products.alerts.backend.models.alert import AlertConfiguration
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.product_analytics.backend.facade.api import record_insight_view
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.anomaly_scores.artifacts import ARTIFACT_UPGRADES, clear_artifact_cache
from products.signals.backend.anomaly_scores.config import (
    AI_JUDGE_PROFILE,
    DEFAULT_LIMITS,
    DEFAULT_PROFILE,
    DISABLED,
    NO_AI_JUDGE,
    AIJudgeConfig,
    AnomalyScoringConfig,
    IntervalScoring,
    ProjectDailyChecks,
    ScoringRun,
    covers_team,
    in_rollout,
    judges_team,
    parse_config,
    read_payload,
    resolve_profile,
)
from products.signals.backend.anomaly_scores.due_list import (
    count_train_backlog,
    record_scored,
    refresh_due_list,
    refresh_team,
)
from products.signals.backend.anomaly_scores.emission import SCORER_DISTINCT_ID, score_events
from products.signals.backend.anomaly_scores.judging import _daily_key, judge_flags, reserve_daily_checks
from products.signals.backend.anomaly_scores.queue import (
    ATTEMPT_COOLDOWN,
    SKIP_COOLDOWN,
    ActiveInsight,
    ActivityReason,
    FirstTrainReport,
    InsightPick,
    QueryBudget,
    ScoredDueBacklog,
    TeamCensus,
    _cooldown_key,
    _empty_train_key,
    _fleet_budget_key,
    _project_budget_key,
    _take_turns,
    _team_loaded_key,
    _too_expensive_key,
    active_insights,
    eligible_teams,
    empty_train_counts,
    is_due,
    load_due_list,
    remaining_budget,
    reserve_queries,
    scored_buckets,
    select_insights,
    too_expensive_counts,
    within_budget,
)
from products.signals.backend.anomaly_scores.refresh import run_refresh
from products.signals.backend.anomaly_scores.scoring import (
    FetchedSeries,
    InsightScores,
    ScoredPoint,
    ScoredSeries,
    StateIdentity,
    TrainedState,
    UnsupportedInsightError,
    detector_version,
    interval_scoring,
    local_scoring,
    state_identity,
    trends_query_for,
)
from products.signals.backend.anomaly_scores.selection import SelectionConfig, Weighting
from products.signals.backend.anomaly_scores.spend import (
    _CACHE_KEY,
    SpendSnapshot,
    SpendStatus,
    TeamSpend,
    cpu_gate,
    read_spend,
)
from products.signals.backend.anomaly_scores.state import RunPlan, load_state, plan_run, save_state
from products.signals.backend.anomaly_scores.tick import (
    ANOMALY_SCOUT_SKILL,
    AnomalyScoringTickInput,
    AnomalyScoringTickPlan,
    AnomalyScoringTickResult,
    AnomalyScoringTickWorkflow,
    ScoreInsightInput,
    ScoreInsightResult,
    _first_train_key,
    capture_census,
    plan_tick,
    run_insight,
    shard_picks,
)
from products.signals.backend.anomaly_scores.watched import watched_insight_ids
from products.signals.backend.contracts import ALERT_SCOPE_SOURCE
from products.signals.backend.models import (
    AnomalyScoringDueInsight,
    AnomalyScoringState,
    SignalScoutConfig,
    SignalSourceConfig,
    SignalTeamConfig,
)
from products.subscriptions.backend.facade.testing import create_subscription

NEW_YORK = ZoneInfo("America/New_York")
ORGANIZATION_ID = "4dc8564d-bd82-1065-2f40-97f7c50f67cf"
NOW = datetime(2026, 10, 22, 12, tzinfo=UTC)


def _enable_analytics_source(team: Team, *, enabled: bool = True) -> None:
    source_product, source_type = ALERT_SCOPE_SOURCE
    SignalSourceConfig.objects.create(
        team=team, source_product=source_product, source_type=source_type, enabled=enabled
    )


def _trends(**source: Any) -> dict[str, Any]:
    return {
        "kind": "InsightVizNode",
        "source": {"kind": "TrendsQuery", "series": [{"kind": "EventsNode", "event": "$pageview"}], **source},
    }


def _scores(*series: ScoredSeries) -> InsightScores:
    return InsightScores(
        interval=IntervalType.DAY, profile="default-v1", detector="zscore", detector_version="v1", series=list(series)
    )


def _series(key: str, starts: list[datetime]) -> ScoredSeries:
    return ScoredSeries(
        series_key=key,
        label=key,
        breakdown_value=None,
        points=[ScoredPoint(bucket_start=start, value=1.0, score=0.5, flag=False, details={}) for start in starts],
    )


_MISSING_OR_MALFORMED_PAYLOADS: list[tuple[str, Any]] = [
    ("missing", None),
    ("not_an_object", "enabled"),
    ("no_enabled", {"organization_ids": [ORGANIZATION_ID]}),
    ("enabled_not_bool", {"enabled": "true", "organization_ids": [ORGANIZATION_ID]}),
    ("disabled", {"enabled": False, "organization_ids": [ORGANIZATION_ID], "allow_team_ids": [2]}),
    ("allowlist_not_a_list", {"enabled": True, "organization_ids": [ORGANIZATION_ID], "allow_team_ids": 2}),
    ("allowlist_null", {"enabled": True, "organization_ids": [ORGANIZATION_ID], "allow_team_ids": None}),
    (
        "allowlist_only_invalid_ids",
        {"enabled": True, "organization_ids": [ORGANIZATION_ID], "allow_team_ids": ["2", True]},
    ),
]


class TestTickConfig(SimpleTestCase):
    @parameterized.expand(_MISSING_OR_MALFORMED_PAYLOADS)
    def test_a_missing_or_malformed_payload_does_no_work(self, _name: str, payload: Any) -> None:
        with (
            patch("products.signals.backend.anomaly_scores.config.read_flag_payload", return_value=payload),
            patch(
                "products.signals.backend.anomaly_scores.tick.select_insights", side_effect=AssertionError("selected")
            ),
        ):
            plan = plan_tick(None, datetime(2026, 10, 22, tzinfo=UTC))

        assert (plan.enabled, plan.picks) == (False, [])

    def test_invalid_fields_fall_back_and_limits_are_capped(self) -> None:
        config = parse_config(
            {
                "enabled": True,
                "organization_ids": [ORGANIZATION_ID, "not-a-uuid"],
                "allow_team_ids": [2, True, "3"],
                "self_driving_organization_percentage": 101,
                "deny_organization_ids": [ORGANIZATION_ID.upper(), "not-a-uuid", 3],
                "intervals": ["minute", "week"],
                "max_insights_per_tick": 0,
                "limits": {"max_backfill_buckets": 100_000, "max_series": -1},
                "train_score_split": "true",
                "train_every_buckets": {"hour": 100_000, "day": 0, "week": 2},
                "active_window_days": "30",
                "first_train_insights_per_tick": 0,
                "first_train_insights_per_project": 0,
                "ai_judge": {
                    "team_ids": [2, "3", True],
                    "organization_percentage": 101,
                    "skip_team_ids": [3, "4"],
                    "max_checks_per_insight_per_run": 100,
                    "max_checks_per_project_per_day": 0,
                },
            }
        )

        assert config.organization_ids == (ORGANIZATION_ID,)
        assert config.allow_team_ids == (2,)
        assert config.self_driving_organization_percentage == 0.0
        assert config.deny_organization_ids == (ORGANIZATION_ID,)
        assert config.intervals == (IntervalType.WEEK,)
        assert config.max_insights_per_tick == DISABLED.max_insights_per_tick
        assert (config.limits.max_backfill_buckets, config.limits.max_series) == (90, 20)
        assert config.train_score_split is False
        assert config.train_every_buckets == {
            IntervalType.HOUR: 168,
            IntervalType.DAY: 7,
            IntervalType.WEEK: 2,
            IntervalType.MONTH: 3,
        }
        assert config.active_window_days == 90
        assert (config.first_train_insights_per_tick, config.first_train_insights_per_project) == (0, 2)
        assert config.ai_judge == AIJudgeConfig(
            team_ids=(2,),
            organization_percentage=0.0,
            skip_team_ids=(3,),
            max_checks_per_insight_per_run=10,
            max_checks_per_project_per_day=50,
        )

    @parameterized.expand(
        [
            # name, shared cap, override map, (cap of team 2, cap of team 3)
            ("shared_cap_above_the_old_maximum", 4000, None, (4000, 4000)),
            ("shared_cap_clamped", 100_000, None, (5000, 5000)),
            ("override", 50, {"2": 3000}, (3000, 50)),
            ("override_below_the_shared_cap", 50, {"2": 10}, (10, 50)),
            ("override_clamped", 50, {"2": 100_000}, (5000, 50)),
            ("empty_override", 50, {}, (50, 50)),
            ("override_not_an_object", 50, [["2", 3000]], (50, 50)),
            ("invalid_entries_ignored", 50, {"2": 0, "3": "3000", "x": 3000, "-3": 3000, "4": True}, (50, 50)),
            ("key_too_long_for_int", 50, {"9" * 5000: 3000, "2": 3000}, (3000, 50)),
            ("one_invalid_entry_keeps_the_valid_ones", 50, {"2": 3000, "3": -1}, (3000, 50)),
        ]
    )
    def test_the_daily_ai_check_cap_by_project(
        self, _name: str, shared: int, by_team: Any, caps: tuple[int, int]
    ) -> None:
        payload: dict[str, Any] = {"max_checks_per_project_per_day": shared}
        if by_team is not None:
            payload["max_checks_per_project_per_day_by_team"] = by_team

        ai_judge = parse_config({"enabled": True, "ai_judge": payload}).ai_judge

        assert (ai_judge.max_checks_per_day(2), ai_judge.max_checks_per_day(3)) == caps

    @parameterized.expand(
        [
            # name, listed, percentage, skipped, judged
            ("not_listed", False, 0.0, False, False),
            ("listed", True, 0.0, False, True),
            ("every_organization", False, 100.0, False, True),
            ("skip_list_wins_over_the_list", True, 0.0, True, False),
            ("skip_list_wins_over_the_percentage", False, 100.0, True, False),
        ]
    )
    def test_the_judge_profile_by_list_percentage_and_skip_list(
        self, _name: str, listed: bool, percentage: float, skipped: bool, judged: bool
    ) -> None:
        team = Team(id=2, organization_id=uuid.UUID(ORGANIZATION_ID))
        ai_judge = AIJudgeConfig(
            team_ids=(2,) if listed else (),
            organization_percentage=percentage,
            skip_team_ids=(2,) if skipped else (),
        )

        assert resolve_profile(team, Insight(), ai_judge) == (AI_JUDGE_PROFILE if judged else DEFAULT_PROFILE)

    @parameterized.expand([("ten_percent", 10.0), ("half", 50.0)])
    def test_the_judge_percentage_uses_the_organization_buckets_of_scoring(self, _name: str, percentage: float) -> None:
        organizations = [uuid.UUID(int=index) for index in range(200)]

        scored = {
            organization
            for organization in organizations
            if in_rollout(AnomalyScoringConfig(self_driving_organization_percentage=percentage), organization)
        }
        judged = {
            organization
            for organization in organizations
            if judges_team(AIJudgeConfig(organization_percentage=percentage), Team(id=1, organization_id=organization))
        }

        assert judged == scored
        assert 0 < len(judged) < len(organizations)

    def test_a_deployment_override_replaces_the_whole_ai_judge_object(self) -> None:
        payload = {
            "enabled": True,
            "ai_judge": {"team_ids": [2], "organization_percentage": 5},
            "deployments": {"US": {"ai_judge": {"organization_percentage": 25}}},
        }

        with (
            override_settings(CLOUD_DEPLOYMENT="US"),
            patch("products.signals.backend.anomaly_scores.config.read_flag_payload", return_value=payload),
        ):
            config = parse_config(read_payload())

        assert config.ai_judge == AIJudgeConfig(organization_percentage=25.0)

    @parameterized.expand([("missing", {}), ("empty", {"allow_team_ids": []})])
    def test_an_absent_or_empty_allowlist_enrolls_every_team_of_the_listed_organizations(
        self, _name: str, allowlist: dict[str, Any]
    ) -> None:
        config = parse_config({"enabled": True, "organization_ids": [ORGANIZATION_ID], **allowlist})

        assert (config.enabled, config.allow_team_ids) == (True, ())

    @parameterized.expand(
        [
            ("no_deployments", "US", {}, 1.0, 8),
            ("matching_deployment", "US", {"deployments": {"US": {"self_driving_organization_percentage": 5}}}, 5.0, 8),
            ("other_deployment", "EU", {"deployments": {"US": {"self_driving_organization_percentage": 5}}}, 1.0, 8),
            ("no_cloud_deployment", None, {"deployments": {"US": {"self_driving_organization_percentage": 5}}}, 1.0, 8),
            ("override_capped", "US", {"deployments": {"US": {"max_insights_per_tick": 100}}}, 1.0, 50),
            (
                "invalid_override_value",
                "US",
                {"deployments": {"US": {"self_driving_organization_percentage": "50"}}},
                0.0,
                8,
            ),
            ("deployments_not_an_object", "US", {"deployments": ["US"]}, 1.0, 8),
            ("override_not_an_object", "US", {"deployments": {"US": 50}}, 1.0, 8),
            (
                "nested_deployments",
                "US",
                {"deployments": {"US": {"self_driving_organization_percentage": 50, "deployments": {}}}},
                1.0,
                8,
            ),
        ]
    )
    def test_the_deployment_override_merges_over_the_top_level_fields(
        self, _name: str, deployment: str | None, overrides: dict[str, Any], percentage: float, max_insights: int
    ) -> None:
        payload = {"enabled": True, "self_driving_organization_percentage": 1, "max_insights_per_tick": 8, **overrides}

        with (
            override_settings(CLOUD_DEPLOYMENT=deployment),
            patch("products.signals.backend.anomaly_scores.config.read_flag_payload", return_value=payload),
        ):
            config = parse_config(read_payload())

        assert (config.enabled, config.self_driving_organization_percentage, config.max_insights_per_tick) == (
            True,
            percentage,
            max_insights,
        )

    @parameterized.expand(
        [
            ("max_insights_per_tick", 51, 50),
            ("max_concurrency", 100, 8),
            ("shards", 100, 8),
            ("max_total_concurrency", 100, 32),
            ("max_queries_per_hour", 1_000_000, 2000),
            ("max_queries_per_project_per_hour", 501, 500),
            ("max_score_queries_per_hour", 1_000_000, 5000),
            ("max_score_queries_per_project_per_hour", 1001, 1000),
            ("max_score_insights_per_tick", 201, 200),
            ("max_train_insights_per_tick", 51, 50),
            ("first_train_insights_per_tick", 51, 50),
            ("first_train_insights_per_project", 11, 10),
            ("active_window_days", 1000, 365),
        ]
    )
    def test_tick_levers_above_their_maximum_parse_to_the_maximum(self, field: str, value: int, expected: int) -> None:
        config = parse_config({"enabled": True, "organization_ids": [ORGANIZATION_ID], field: value})

        assert getattr(config, field) == expected

    @parameterized.expand(
        [
            ("defaults", {}, 1, 2),
            ("shards_within_the_total", {"shards": 4}, 4, 2),
            ("total_lowers_the_shards", {"shards": 8, "max_concurrency": 4, "max_total_concurrency": 12}, 3, 4),
            ("total_below_one_shard", {"shards": 4, "max_concurrency": 4, "max_total_concurrency": 2}, 1, 2),
        ]
    )
    def test_the_total_concurrency_bounds_the_shards(
        self, _name: str, levers: dict[str, int], shards: int, concurrency: int
    ) -> None:
        fan_out = parse_config({"enabled": True, "organization_ids": [ORGANIZATION_ID], **levers}).fan_out()

        assert (fan_out.shards, fan_out.concurrency) == (shards, concurrency)

    @parameterized.expand(
        [
            ("defaults", {}, 20, 2),
            # A payload from before the split keeps its per-tick cap for train steps.
            ("only_the_old_cap", {"max_insights_per_tick": 8}, 20, 8),
            (
                "per_pass_caps",
                {"max_insights_per_tick": 8, "max_score_insights_per_tick": 40, "max_train_insights_per_tick": 3},
                40,
                3,
            ),
        ]
    )
    def test_each_pass_gets_its_own_cap(
        self, _name: str, levers: dict[str, int], score_cap: int, train_cap: int
    ) -> None:
        config = parse_config({**_SPLIT_PAYLOAD, **levers})

        assert (config.max_score_insights_per_tick, config.max_train_insights_per_tick) == (score_cap, train_cap)


class TestShardPicks(SimpleTestCase):
    @parameterized.expand(
        [
            ("one_shard_keeps_the_plan_order", 1, [[(1, 1), (2, 2), (1, 3), (3, 4), (1, 5), (2, 6)]]),
            ("the_largest_team_goes_alone", 2, [[(1, 1), (1, 3), (1, 5)], [(2, 2), (3, 4), (2, 6)]]),
            ("no_empty_shard", 5, [[(1, 1), (1, 3), (1, 5)], [(2, 2), (2, 6)], [(3, 4)]]),
        ]
    )
    def test_each_team_goes_to_one_shard_in_plan_order(
        self, _name: str, shards: int, expected: list[list[tuple[int, int]]]
    ) -> None:
        picks = [
            InsightPick(team_id=team_id, insight_id=insight_id, scored_through={})
            for team_id, insight_id in [(1, 1), (2, 2), (1, 3), (3, 4), (1, 5), (2, 6)]
        ]

        lists = shard_picks(picks, shards)

        assert [[(pick.team_id, pick.insight_id) for pick in shard] for shard in lists] == expected


class TestCpuGate(SimpleTestCase):
    @parameterized.expand(
        [
            ("limits_off", 0, 0, None, False, SpendStatus.FRESH, set(), set()),
            ("team_over_its_limit", 10, 0, None, False, SpendStatus.FRESH, {1}, set()),
            ("fleet_near_its_limit_stops_train", 0, 20, None, False, SpendStatus.FRESH, set(), {ScoringRun.TRAIN}),
            (
                "fleet_at_its_limit_stops_both",
                0,
                17,
                None,
                False,
                SpendStatus.FRESH,
                set(),
                {ScoringRun.TRAIN, ScoringRun.SCORE},
            ),
            (
                "recent_cache_skips_the_read",
                10,
                17,
                5,
                True,
                SpendStatus.FRESH,
                {1},
                {ScoringRun.TRAIN, ScoringRun.SCORE},
            ),
            ("stale_spend_blocks_nothing", 10, 17, 40, True, SpendStatus.STALE, set(), set()),
            ("missing_spend_blocks_nothing", 10, 17, None, True, SpendStatus.MISSING, set(), set()),
        ]
    )
    def test_cpu_limits_block_only_with_fresh_spend(
        self,
        _name: str,
        project_limit: int,
        fleet_limit: int,
        cached_minutes_ago: int | None,
        read_fails: bool,
        status: SpendStatus,
        blocked_teams: set[int],
        blocked_runs: set[ScoringRun],
    ) -> None:
        def snapshot(read_at: datetime) -> SpendSnapshot:
            return SpendSnapshot(
                day=read_at.date(),
                read_at=read_at,
                teams={1: TeamSpend(cpu_seconds=12.0, read_bytes=100), 2: TeamSpend(cpu_seconds=5.0, read_bytes=50)},
            )

        cache.delete(_CACHE_KEY)
        if cached_minutes_ago is not None:
            cache.set(_CACHE_KEY, snapshot(NOW - timedelta(minutes=cached_minutes_ago)))
        config = AnomalyScoringConfig(
            enabled=True,
            max_cpu_seconds_per_project_per_day=project_limit,
            max_fleet_cpu_seconds_per_day=fleet_limit,
        )

        with patch(
            "products.signals.backend.anomaly_scores.spend.read_spend",
            side_effect=ClickHouseQueryTimeOut() if read_fails else snapshot,
        ):
            gate = cpu_gate(config, NOW)

        assert (gate.status, set(gate.blocked_teams), set(gate.blocked_runs)) == (status, blocked_teams, blocked_runs)


class TestQueryBudget(SimpleTestCase):
    @parameterized.expand(
        [
            # The second insight does not fit the 2 queries left, and the cheaper third one does.
            (
                "project_budget_skips_to_cheaper",
                {1: 1, 2: 1, 3: 1},
                QueryBudget(fleet=100, projects={1: 5}),
                10,
                [1, 3],
                1,
                0,
            ),
            (
                "fleet_budget_spans_projects",
                {1: 1, 2: 2, 3: 3},
                QueryBudget(fleet=4, projects={1: 30, 2: 30, 3: 30}),
                10,
                [1],
                2,
                0,
            ),
            ("project_spent", {1: 1, 2: 2, 3: 2}, QueryBudget(fleet=100, projects={1: 30, 2: 0}), 10, [1], 2, 0),
            ("tick_cap", {1: 1, 2: 1, 3: 1}, QueryBudget(fleet=100, projects={1: 30}), 1, [1], 0, 0),
            # Another tick reserved the queries after the snapshot.
            ("reservation_fails", {1: 1, 2: 1, 3: 1}, QueryBudget(fleet=100, projects={1: 30}), 10, [2, 3], 1, 1),
            # The train budget is spent, and the score step of the second insight charges its own budget.
            (
                "score_step_uses_its_own_budget",
                {1: 1, 2: 1, 3: 1},
                QueryBudget(fleet=0, projects={1: 0}),
                10,
                [2],
                2,
                0,
                QueryBudget(fleet=5, projects={1: 5}),
            ),
            # A score step does not fit a spent score budget, even with train budget left.
            (
                "score_budget_spent",
                {1: 1, 2: 1, 3: 1},
                QueryBudget(fleet=100, projects={1: 30}),
                10,
                [1, 3],
                1,
                0,
                QueryBudget(fleet=0, projects={1: 0}),
            ),
            # The train pass passes over a score step, and does not count it as a budget skip.
            (
                "other_pass_kind_passed_over",
                {1: 1, 2: 1, 3: 1},
                QueryBudget(fleet=100, projects={1: 30}),
                10,
                [1, 3],
                0,
                0,
                None,
                ScoringRun.SCORE,
            ),
        ]
    )
    def test_the_walk_skips_picks_over_budget_and_continues(
        self,
        _name: str,
        team_ids: dict[int, int],
        budget: QueryBudget,
        limit: int,
        expected: list[int],
        skipped: int,
        refused_reservations: int,
        score_budget: QueryBudget | None = None,
        second_run: ScoringRun | None = None,
    ) -> None:
        plans = {
            1: RunPlan(queries=3),
            2: RunPlan(queries=3, run=ScoringRun.SCORE if score_budget else second_run),
            3: RunPlan(queries=2),
        }
        budgets = {ScoringRun.TRAIN: budget}
        if score_budget is not None:
            budgets[ScoringRun.SCORE] = score_budget
        calls: list[RunPlan] = []

        def reserve(team_id: int, plan: RunPlan) -> bool:
            calls.append(plan)
            return len(calls) > refused_reservations

        picked, skipped_count = within_budget(
            [1, 2, 3], team_ids, budgets, limit, lambda ids: {i: plans[i] for i in ids}, reserve
        )

        assert (list(picked), skipped_count) == (expected, skipped)
        assert picked == {insight_id: plans[insight_id] for insight_id in expected}

    @parameterized.expand(
        [
            ("fleet_spent", QueryBudget(fleet=0, projects={1: 30, 2: 30}), []),
            ("one_project_spent", QueryBudget(fleet=100, projects={1: 0, 2: 30}), [[2, 4]]),
        ]
    )
    def test_costs_load_only_for_insights_a_budget_can_still_fit(
        self, _name: str, budget: QueryBudget, loaded: list[list[int]]
    ) -> None:
        batches: list[list[int]] = []

        def plans_for(insight_ids: list[int]) -> dict[int, RunPlan]:
            batches.append(insight_ids)
            return dict.fromkeys(insight_ids, RunPlan(queries=1))

        within_budget(
            [1, 2, 3, 4],
            {1: 1, 2: 2, 3: 1, 4: 2},
            {ScoringRun.TRAIN: budget},
            10,
            plans_for,
            lambda _team, _plan: True,
        )

        assert batches == loaded

    @parameterized.expand([(ScoringRun.TRAIN, ScoringRun.SCORE), (ScoringRun.SCORE, ScoringRun.TRAIN)])
    def test_a_reservation_takes_both_budgets_or_neither_and_resets_each_hour(
        self, kind: ScoringRun, other: ScoringRun
    ) -> None:
        config = AnomalyScoringConfig(
            enabled=True,
            max_queries_per_hour=10,
            max_queries_per_project_per_hour=6,
            max_score_queries_per_hour=10,
            max_score_queries_per_project_per_hour=6,
        )
        next_hour = NOW + timedelta(hours=1)
        for now in (NOW, next_hour):
            for budget in ScoringRun:
                cache.delete_many(
                    [
                        _fleet_budget_key(now, budget),
                        _project_budget_key(1, now, budget),
                        _project_budget_key(2, now, budget),
                    ]
                )

        reserved = [
            reserve_queries(config, team_id, queries, NOW + timedelta(minutes=minute), kind)
            for team_id, queries, minute in [(1, 3, 0), (1, 3, 10), (1, 1, 20), (2, 4, 30), (2, 1, 40)]
        ]

        assert reserved == [True, True, False, True, False]
        assert remaining_budget(config, [1, 2], NOW, kind) == QueryBudget(fleet=0, projects={1: 0, 2: 2})
        assert remaining_budget(config, [1, 2], NOW, other) == QueryBudget(fleet=10, projects={1: 6, 2: 6})
        assert remaining_budget(config, [1, 2], next_hour, kind) == QueryBudget(fleet=10, projects={1: 6, 2: 6})


class TestTickSelection(SimpleTestCase):
    @parameterized.expand(
        [
            ("never_scored", IntervalType.DAY, UTC, None, datetime(2026, 10, 22, tzinfo=UTC), True),
            # The bucket after 20 October ends at midnight on the 22nd, plus a slot of up to an hour.
            (
                "next_day_ongoing",
                IntervalType.DAY,
                UTC,
                datetime(2026, 10, 20, tzinfo=UTC),
                datetime(2026, 10, 21, 23, tzinfo=UTC),
                False,
            ),
            (
                "next_day_complete",
                IntervalType.DAY,
                UTC,
                datetime(2026, 10, 20, tzinfo=UTC),
                datetime(2026, 10, 22, 1, 1, tzinfo=UTC),
                True,
            ),
            (
                "next_week_ongoing",
                IntervalType.WEEK,
                UTC,
                datetime(2026, 10, 5, tzinfo=UTC),
                datetime(2026, 10, 18, tzinfo=UTC),
                False,
            ),
            (
                "next_week_complete",
                IntervalType.WEEK,
                UTC,
                datetime(2026, 10, 5, tzinfo=UTC),
                datetime(2026, 10, 19, 1, 1, tzinfo=UTC),
                True,
            ),
        ]
    )
    def test_an_insight_is_due_once_the_bucket_after_its_newest_scored_one_completes(
        self,
        _name: str,
        interval: IntervalType,
        timezone: ZoneInfo,
        newest_bucket: datetime | None,
        now: datetime,
        due: bool,
    ) -> None:
        insight = ActiveInsight(team_id=1, insight_id=7, interval=interval)

        assert is_due(insight, newest_bucket, timezone, now) is due

    def test_teams_take_turns_in_an_order_that_changes_with_the_tick(self) -> None:
        team_orders = {1: [11, 12], 1_000_000: [21, 22]}
        ticks = [NOW + timedelta(minutes=10 * index) for index in range(50)]

        orders = [_take_turns(team_orders, tick) for tick in ticks]

        assert {order[0] for order in orders} == {11, 21}
        assert all(order in ([11, 21, 12, 22], [21, 11, 22, 12]) for order in orders)
        assert all(_take_turns(team_orders, tick) == order for tick, order in zip(ticks, orders))


class TestScoreEvents(SimpleTestCase):
    def test_a_revisit_emits_every_bucket_after_the_newest_scored_one_of_each_series(self) -> None:
        starts = [datetime(2026, 10, day, tzinfo=NEW_YORK) for day in range(15, 20)]
        scores = _scores(_series("scored", starts), _series("new", starts))

        events = score_events(
            team_id=1,
            insight_id=7,
            scores=scores,
            scored_through={"scored": starts[2].astimezone(UTC)},
            scored_at=datetime(2026, 10, 22, tzinfo=UTC),
        )

        emitted = [
            (event["properties"]["$anomaly_series_key"], event["properties"]["$anomaly_bucket_start"])
            for event in events
        ]
        assert emitted == [("scored", start.isoformat()) for start in starts[3:]] + [
            ("new", start.isoformat()) for start in starts
        ]

    def test_a_bucket_repeated_at_a_dst_fall_back_is_emitted_once(self) -> None:
        # Trends returns the 01:00 bucket twice on the fall-back night, and both parse to the same instant.
        starts = [datetime(2026, 11, 1, 0, tzinfo=NEW_YORK), datetime(2026, 11, 1, 1, tzinfo=NEW_YORK)]
        starts.append(starts[-1])

        events = score_events(
            team_id=1,
            insight_id=7,
            scores=_scores(_series("hourly", starts)),
            scored_through={},
            scored_at=datetime(2026, 11, 2, tzinfo=UTC),
        )

        assert [event["properties"]["$anomaly_bucket_start"] for event in events] == [
            start.isoformat() for start in starts[:2]
        ]

    def test_the_event_carries_the_bucket_start_and_null_score_and_flag_during_warm_up(self) -> None:
        start = datetime(2026, 10, 19, tzinfo=NEW_YORK)
        series = ScoredSeries(
            series_key="series",
            label="Pageviews",
            breakdown_value=None,
            points=[
                ScoredPoint(bucket_start=start, value=3.0, score=None, flag=None, details={}),
                ScoredPoint(
                    bucket_start=start + timedelta(days=1), value=90.0, score=0.99, flag=True, details={"mean": 3.0}
                ),
            ],
        )

        def emit_at(scored_at: datetime) -> list[dict[str, Any]]:
            return score_events(team_id=1, insight_id=7, scores=_scores(series), scored_through={}, scored_at=scored_at)

        warm_up, flagged = emit_at(datetime(2026, 10, 22, tzinfo=UTC))

        assert warm_up["event"] == "$anomaly_score"
        assert warm_up["distinct_id"] == SCORER_DISTINCT_ID
        assert warm_up["timestamp"] == "2026-10-19T04:00:00+00:00"
        assert warm_up["options"] == {"process_person_profile": False}
        assert warm_up["properties"]["$anomaly_bucket_start"] == "2026-10-19T00:00:00-04:00"
        assert (warm_up["properties"]["$anomaly_score"], warm_up["properties"]["$anomaly_flag"]) == (None, None)
        assert (flagged["properties"]["$anomaly_score"], flagged["properties"]["$anomaly_flag"]) == (0.99, 1)
        # A resent bucket keeps its uuid, so ClickHouse replaces the earlier row instead of adding one.
        assert [event["event_uuid"] for event in emit_at(datetime(2026, 10, 23, tzinfo=UTC))] == [
            warm_up["event_uuid"],
            flagged["event_uuid"],
        ]


class TestRunInsight(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.delete(_too_expensive_key(7))
        self.addCleanup(cache.delete, _too_expensive_key(7))

    def _run(self, error: Exception, too_expensive: int = 0) -> tuple[str, list[Any], MagicMock, dict[str, Any]]:
        tick = "products.signals.backend.anomaly_scores.tick"
        client = MagicMock()
        capture = MagicMock()
        mark_attempted = MagicMock()
        with (
            patch(f"{tick}.ph_background_capture", return_value=capture),
            patch(
                f"{tick}.insights_including_soft_deleted_for_team",
                return_value=[Insight(id=7, saved=True, deleted=False)],
            ),
            patch(f"{tick}.Team"),
            patch(f"{tick}.score_insight", side_effect=error),
            patch(f"{tick}.mark_attempted", mark_attempted),
            patch("products.signals.backend.anomaly_scores.queue.mark_attempted", mark_attempted),
            patch(f"{tick}.record_failed") as record_failed,
            patch("products.signals.backend.anomaly_scores.metrics.posthoganalytics.default_client", client),
        ):
            pick = InsightPick(
                team_id=1, insight_id=7, scored_through={}, interval=IntervalType.DAY, too_expensive=too_expensive
            )
            try:
                status = run_insight(ScoreInsightInput(pick=pick), NOW).status
            except Exception:
                status = "raised"
        cooldowns = [call.args[1] for call in mark_attempted.call_args_list]
        # The due list row waits as long as the cache cooldown, so a failed pick does not stay due.
        [row_cooldown] = [call.args[3] for call in record_failed.call_args_list]
        assert row_cooldown == cooldowns[-1]
        [pick_event] = [
            call.kwargs for call in capture.call_args_list if call.kwargs["event"] == "anomaly scoring pick"
        ]
        return status, cooldowns, client.metrics, pick_event["properties"]

    @parameterized.expand(
        [
            ("timeout", ClickHouseQueryTimeOut(), "too_expensive"),
            ("too_many_bytes", CHQueryErrorTooManyBytes("Limit for bytes to read exceeded"), "too_expensive"),
            ("access_denied", TableAccessDeniedError("no access"), "access_denied"),
            ("unknown_table", QueryError("Unknown table `deleted_table`."), "broken_query"),
            ("invalid_query", ValidationError("Not supported.", code="unsupported_settings"), "broken_query"),
            ("unsupported", UnsupportedInsightError("not trends"), "unsupported"),
        ]
    )
    def test_a_known_failure_returns_its_status_and_waits_a_day(
        self, _name: str, error: Exception, expected: str
    ) -> None:
        status, cooldowns, metrics, pick_event = self._run(error)

        assert status == expected
        assert cooldowns[-1] == SKIP_COOLDOWN
        metrics.count.assert_any_call(
            "anomaly_scoring.picks", 1, attributes={"status": expected, "interval": IntervalType.DAY.value}
        )
        assert {key: pick_event[key] for key in ("team_id", "insight_id", "interval", "status", "queries")} == {
            "team_id": 1,
            "insight_id": 7,
            "interval": IntervalType.DAY.value,
            "status": expected,
            "queries": 1,
        }

    def test_consecutive_too_expensive_visits_grow_the_cooldown_and_a_success_resets_it(self) -> None:
        cooldowns = []
        streaks = []
        for error in [
            ClickHouseQueryTimeOut(),
            ClickHouseAtCapacity(),
            ClickHouseClusterMemoryLimitExceeded(),
            ClickHouseQueryMemoryLimitExceeded(),
            ClickHouseQueryTimeOut(),
            ClickHouseQueryTimeOut(),
            ClickHouseQueryTimeOut(),
        ]:
            _status, visit_cooldowns, _metrics, pick_event = self._run(error, too_expensive_counts([7]).get(7, 0))
            cooldowns.append(visit_cooldowns[-1])
            streaks.append(pick_event["too_expensive_streak"])

        assert cooldowns == [
            SKIP_COOLDOWN,
            ATTEMPT_COOLDOWN,
            ATTEMPT_COOLDOWN,
            timedelta(days=3),
            timedelta(days=7),
            timedelta(days=30),
            timedelta(days=30),
        ]
        assert streaks == [1, 1, 1, 2, 3, 4, 5]

        capture = MagicMock()
        with (
            patch("products.signals.backend.anomaly_scores.tick.ph_background_capture", return_value=capture),
            patch(
                "products.signals.backend.anomaly_scores.tick._score_pick",
                return_value=ScoreInsightResult(status="up_to_date", events=0),
            ),
        ):
            pick = InsightPick(team_id=1, insight_id=7, scored_through={}, too_expensive=5)
            run_insight(ScoreInsightInput(pick=pick), NOW)

        assert too_expensive_counts([7]) == {}
        assert capture.call_args.kwargs["properties"]["too_expensive_streak"] == 0

    def _finish_pick(self, result: ScoreInsightResult, interval: IntervalType) -> tuple[list[Any], dict[str, Any]]:
        tick = "products.signals.backend.anomaly_scores.tick"
        capture = MagicMock()
        mark_attempted = MagicMock()
        with (
            patch(f"{tick}.ph_background_capture", return_value=capture),
            patch(f"{tick}._score_pick", return_value=result),
            patch("products.signals.backend.anomaly_scores.queue.mark_attempted", mark_attempted),
            patch(f"{tick}.record_failed") as record_failed,
        ):
            pick = InsightPick(
                team_id=1,
                insight_id=7,
                scored_through={},
                interval=interval,
                empty_train=empty_train_counts([7]).get(7, 0),
            )
            run_insight(ScoreInsightInput(pick=pick), NOW)
        row_cooldowns = [call.args[3] for call in record_failed.call_args_list]
        assert row_cooldowns == [call.args[1] for call in mark_attempted.call_args_list]
        return row_cooldowns, capture.call_args.kwargs["properties"]

    @parameterized.expand(
        [
            (IntervalType.HOUR, [timedelta(days=1), timedelta(days=3), timedelta(days=7), timedelta(days=7)]),
            (IntervalType.WEEK, [timedelta(days=7)] * 4),
            (IntervalType.MONTH, [timedelta(days=31)] * 4),
        ]
    )
    def test_consecutive_empty_train_picks_grow_the_cooldown_and_series_reset_it(
        self, interval: IntervalType, expected: list[timedelta]
    ) -> None:
        cache.delete(_empty_train_key(7))
        self.addCleanup(cache.delete, _empty_train_key(7))
        empty = ScoreInsightResult(status="up_to_date", events=0, series=0, run=ScoringRun.TRAIN)

        visits = [self._finish_pick(empty, interval) for _ in expected]

        assert [cooldown for cooldowns, _event in visits for cooldown in cooldowns] == expected
        assert [event["empty_train_streak"] for _cooldowns, event in visits] == [1, 2, 3, 4]

        recovered = ScoreInsightResult(status="scored", events=3, series=1, run=ScoringRun.TRAIN)
        cooldowns, event = self._finish_pick(recovered, interval)
        assert cooldowns == []
        assert event["empty_train_streak"] == 0
        assert empty_train_counts([7]) == {}

    @parameterized.expand(
        [
            ("train_with_series", ScoreInsightResult(status="up_to_date", events=0, series=2, run=ScoringRun.TRAIN)),
            (
                "score_with_no_new_bucket",
                ScoreInsightResult(status="up_to_date", events=0, series=0, run=ScoringRun.SCORE),
            ),
        ]
    )
    def test_a_pick_with_no_new_events_is_not_an_empty_train_pick(self, _name: str, result: ScoreInsightResult) -> None:
        cache.delete(_empty_train_key(7))
        self.addCleanup(cache.delete, _empty_train_key(7))

        cooldowns, event = self._finish_pick(result, IntervalType.DAY)

        assert cooldowns == []
        assert event["empty_train_streak"] == 0

    def test_a_full_cluster_returns_at_capacity_and_waits_an_hour(self) -> None:
        status, cooldowns, _metrics, _pick_event = self._run(ClickHouseAtCapacity())

        assert status == "at_capacity"
        assert SKIP_COOLDOWN not in cooldowns

    @parameterized.expand(
        [
            ("cluster_memory", ClickHouseClusterMemoryLimitExceeded(), KillSwitchLevel.OFF),
            (
                "internal_resolver",
                ResolutionError("Type already resolved for Field (FieldType). Can't run again."),
                KillSwitchLevel.OFF,
            ),
            ("unknown", RuntimeError("boom"), KillSwitchLevel.OFF),
            (
                "too_many_bytes_under_kill_switch",
                CHQueryErrorTooManyBytes("Limit for bytes to read exceeded"),
                KillSwitchLevel.LIGHT,
            ),
        ]
    )
    def test_any_other_failure_raises_and_waits_an_hour(
        self, _name: str, error: Exception, kill_switch: KillSwitchLevel
    ) -> None:
        with patch("posthog.hogql_queries.query_failure_handling.get_kill_switch_level", return_value=kill_switch):
            status, cooldowns, _metrics, pick_event = self._run(error)

        assert status == "raised"
        assert SKIP_COOLDOWN not in cooldowns
        assert pick_event["status"] == "errored"


class TestCaptureCensus(SimpleTestCase):
    def test_each_team_gets_one_census_event_per_utc_day(self) -> None:
        census = [
            TeamCensus(team_id=team_id, active=1, active_reasons={"viewed": 1}, active_intervals={"day": 1})
            for team_id in (901, 902)
        ]
        days = [NOW, NOW + timedelta(hours=11), NOW + timedelta(days=1)]
        cache.delete_many(
            [
                f"signals:anomaly_scoring:census:{day.date().isoformat()}:{team_id}"
                for day in days
                for team_id in (901, 902)
            ]
        )
        capture = MagicMock()

        with patch("products.signals.backend.anomaly_scores.tick.ph_background_capture", return_value=capture):
            for now in days:
                capture_census(census, now)

        sent = [
            (call.kwargs["properties"]["census_date"], call.kwargs["properties"]["team_id"])
            for call in capture.call_args_list
        ]
        assert sent == [("2026-10-22", 901), ("2026-10-22", 902), ("2026-10-23", 901), ("2026-10-23", 902)]


class TestTrainScoreSplit(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.team.timezone = "UTC"
        self.team.save()
        self.blobs: dict[str, bytes] = {}
        storage = "products.signals.backend.anomaly_scores.artifacts.object_storage"
        for name, fake in [
            ("write", lambda key, blob: self.blobs.__setitem__(key, blob)),
            ("read_bytes", lambda key, missing_ok: self.blobs.get(key)),
            ("delete", lambda key: self.blobs.pop(key, None)),
        ]:
            patcher = patch(f"{storage}.{name}", side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        clear_artifact_cache()
        self.addCleanup(clear_artifact_cache)

    def _run(
        self,
        insight: Insight,
        pick: InsightPick,
        now: datetime,
        data: list[float],
        ai_judge: AIJudgeConfig = NO_AI_JUDGE,
        history_error: Exception | None = None,
    ) -> tuple[ScoreInsightResult, list[dict[str, Any]]]:
        days = [(now - timedelta(days=len(data) - 1 - day)).strftime("%Y-%m-%d") for day in range(len(data))]
        results = [{"order": 0, "label": "pageview", "days": days, "data": data, "breakdown_value": None}]
        capture = MagicMock()
        with (
            patch("products.signals.backend.anomaly_scores.scoring.TrendsQueryRunner") as runner,
            patch("products.signals.backend.anomaly_scores.tick.emit") as emit,
            patch("products.signals.backend.anomaly_scores.tick.mark_attempted"),
            patch("products.signals.backend.anomaly_scores.tick.ph_background_capture", return_value=capture),
        ):
            runner.return_value.run.return_value = MagicMock(results=results)
            if history_error is not None:
                # The second fetch of a pick is the judge's history.
                runner.return_value.run.side_effect = [MagicMock(results=results), history_error]
            result = run_insight(ScoreInsightInput(pick=pick, ai_judge=ai_judge), now)
        self.fetched_ranges = [call.kwargs["query"].dateRange.date_from for call in runner.call_args_list]
        [self.pick_event] = [
            call.kwargs["properties"]
            for call in capture.call_args_list
            if call.kwargs["event"] == "anomaly scoring pick"
        ]
        return result, emit.call_args.args[1] if emit.called else []

    def _train(
        self, insight: Insight, trained_at: datetime, ai_judge: AIJudgeConfig = NO_AI_JUDGE
    ) -> list[dict[str, Any]]:
        values = [float(value) for value in np.random.default_rng(4).normal(100, 5, size=100)]
        _result, events = self._run(
            insight,
            InsightPick(team_id=self.team.id, insight_id=insight.id, scored_through={}, run=ScoringRun.TRAIN),
            trained_at,
            values,
            ai_judge,
        )
        self.values = values
        return events

    def _score_pick(self, insight: Insight, trained: list[dict[str, Any]]) -> InsightPick:
        return InsightPick(
            team_id=self.team.id,
            insight_id=insight.id,
            scored_through={trained[-1]["properties"]["$anomaly_series_key"]: datetime(2026, 10, 19, tzinfo=UTC)},
            run=ScoringRun.SCORE,
        )

    def test_a_train_pick_stores_the_artifact_that_the_next_score_pick_scores_with(self) -> None:
        insight = Insight.objects.create(team=self.team, saved=True, query=_trends(interval="day"))
        trained_at = datetime(2026, 10, 20, 0, 30, tzinfo=UTC)
        trained = self._train(insight, trained_at)
        first_key = AnomalyScoringState.objects.for_team(self.team.id).get(insight_id=insight.id).artifact_key
        _result, scored = self._run(
            insight,
            self._score_pick(insight, trained),
            trained_at + timedelta(days=2),
            [*self.values[-4:], 500.0, 100.0],
        )
        self._train(insight, trained_at + timedelta(days=7))

        assert {event["properties"]["$anomaly_run"] for event in trained} == {"train"}
        assert [
            (
                event["properties"]["$anomaly_run"],
                event["properties"]["$anomaly_bucket_start"],
                event["properties"]["$anomaly_flag"],
            )
            for event in scored
        ] == [("score", "2026-10-20T00:00:00+00:00", 0), ("score", "2026-10-21T00:00:00+00:00", 1)]
        # A score step names the train time of its model, so a reader can tell a stale-model score apart.
        assert {event["properties"]["$anomaly_trained_at"] for event in scored} == {trained_at.isoformat()}
        model_ids = {event["properties"]["$anomaly_model_id"] for event in [*trained, *scored]}
        assert model_ids == {first_key.rsplit("/", 1)[-1]}
        state = AnomalyScoringState.objects.for_team(self.team.id).get(insight_id=insight.id)
        assert state.trained_at == trained_at + timedelta(days=7)
        # A retrain replaces the blob and deletes the previous one.
        assert list(self.blobs) == [state.artifact_key] != [first_key]

    @parameterized.expand(
        [
            ("no_new_flag", 100.0, True, False, ["-6d"], 0),
            ("flagged", 500.0, True, False, ["-6d", "-62d"], 1),
            ("flagged_without_consent", 500.0, False, False, ["-6d"], 0),
            ("flagged_past_the_daily_cap", 500.0, True, True, ["-6d"], 0),
        ]
    )
    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_a_default_v2_score_pick_fetches_the_judge_history_only_for_a_flag_the_judge_is_asked_about(
        self, _name: str, newest: float, consent: bool, daily_cap_spent: bool, fetched: list[str], calls: int
    ) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        self.organization.is_ai_data_processing_approved = consent
        self.organization.save()
        ai_judge = AIJudgeConfig(team_ids=(self.team.id,), max_checks_per_project_per_day=1)
        insight = Insight.objects.create(team=self.team, saved=True, query=_trends(interval="day"))
        trained_at = datetime(2026, 10, 20, 0, 30, tzinfo=UTC)
        with fake_judge_model(is_anomaly=False, rationale="Normal."):
            trained = self._train(insight, trained_at, ai_judge)
        cache.clear()
        scored_at = trained_at + timedelta(days=2)
        if daily_cap_spent:
            reserve_daily_checks(_daily_key(self.team.id, scored_at), 1, 1)

        with (
            time_machine.travel(scored_at, tick=False),
            fake_judge_model(is_anomaly=False, rationale="Normal.") as requests,
        ):
            result, events = self._run(
                insight, self._score_pick(insight, trained), scored_at, [*self.values[-4:], newest, 100.0], ai_judge
            )
            score_budget_spent = cache.get(_project_budget_key(self.team.id, scored_at, ScoringRun.SCORE), 0)

        assert result.run == ScoringRun.SCORE
        zscore_flagged = [
            event["properties"]["$anomaly_bucket_start"]
            for event in events
            if json.loads(event["properties"]["$anomaly_details"])["members"][0]["state"] == "fired"
        ]
        assert zscore_flagged == ([] if newest == 100.0 else ["2026-10-21T00:00:00+00:00"])
        assert self.fetched_ranges == fetched
        assert len(requests) == calls
        assert (self.pick_event["queries"], self.pick_event["ai_history_fetched"]) == (len(fetched), len(fetched) > 1)
        assert score_budget_spent == len(fetched) - 1

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_a_judge_history_fetch_that_fails_still_charges_its_queries_and_keeps_the_daily_cap(self) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        ai_judge = AIJudgeConfig(team_ids=(self.team.id,), max_checks_per_project_per_day=1)
        insight = Insight.objects.create(team=self.team, saved=True, query=_trends(interval="day"))
        trained_at = datetime(2026, 10, 20, 0, 30, tzinfo=UTC)
        with fake_judge_model(is_anomaly=False, rationale="Normal."):
            trained = self._train(insight, trained_at, ai_judge)
        cache.clear()
        scored_at = trained_at + timedelta(days=2)

        with (
            time_machine.travel(scored_at, tick=False),
            fake_judge_model(is_anomaly=False, rationale="Normal.") as requests,
        ):
            result, _events = self._run(
                insight,
                self._score_pick(insight, trained),
                scored_at,
                [*self.values[-4:], 500.0, 100.0],
                ai_judge,
                history_error=ClickHouseQueryTimeOut(),
            )
            score_budget_spent = cache.get(_project_budget_key(self.team.id, scored_at, ScoringRun.SCORE), 0)
            daily_cap_left = reserve_daily_checks(_daily_key(self.team.id, scored_at), 1, 1)

        assert result.status == "too_expensive"
        assert self.fetched_ranges == ["-6d", "-62d"]
        assert len(requests) == 0
        assert score_budget_spent == 1
        assert daily_cap_left == 1

    @parameterized.expand(
        [
            ("corrupt", "artifact_unavailable"),
            ("missing", "artifact_unavailable"),
            ("older_schema", "artifact_unavailable"),
            ("older_schema_with_upgrade", "scored"),
        ]
    )
    def test_an_artifact_blob_that_fails_its_check_and_has_no_upgrade_makes_the_next_visit_train(
        self, case: str, status: str
    ) -> None:
        insight = Insight.objects.create(team=self.team, saved=True, query=_trends(interval="day"))
        trained_at = datetime(2026, 10, 20, 0, 30, tzinfo=UTC)
        trained = self._train(insight, trained_at)
        state = AnomalyScoringState.objects.for_team(self.team.id).get(insight_id=insight.id)
        key = state.artifact_key
        clear_artifact_cache()
        if case == "missing":
            del self.blobs[key]
        elif case == "corrupt":
            self.blobs[key] = b"{}"
        else:
            stored = json.loads(self.blobs[key])
            for artifact in stored["series"].values():
                artifact["schema_version"] = ARTIFACT_SCHEMA_VERSION - 1
            self.blobs[key] = json.dumps(stored).encode()
            state.artifact_sha256 = hashlib.sha256(self.blobs[key]).hexdigest()
            state.save()
        scored_at = trained_at + timedelta(days=2)
        upgrades = {}
        if case == "older_schema_with_upgrade":
            upgrades[ARTIFACT_SCHEMA_VERSION - 1] = lambda artifact: dataclasses.replace(
                artifact, schema_version=ARTIFACT_SCHEMA_VERSION
            )

        with patch.dict(ARTIFACT_UPGRADES, upgrades):
            result, events = self._run(insight, self._score_pick(insight, trained), scored_at, self.values[-6:])
            plan = plan_run(insight, self.team, load_state(self.team, insight), parse_config(_SPLIT_PAYLOAD), scored_at)

        assert (result.status, result.run, bool(events)) == (status, ScoringRun.SCORE, status == "scored")
        assert plan.run == (ScoringRun.SCORE if status == "scored" else ScoringRun.TRAIN)

    @parameterized.expand([("default_v1", False), ("default_v2", True)])
    def test_a_detector_change_keeps_the_stored_model_scoring_until_a_train_step_replaces_it(
        self, _name: str, judged: bool
    ) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        ai_judge = AIJudgeConfig(team_ids=(self.team.id,)) if judged else NO_AI_JUDGE
        profile = AI_JUDGE_PROFILE if judged else DEFAULT_PROFILE
        current = profile.intervals[IntervalType.DAY]
        older_local = {**local_scoring(current).detector, "threshold": 0.9}
        older = dataclasses.replace(
            current,
            detector={**current.detector, "detectors": [older_local, {"type": "llm"}]} if judged else older_local,
        )
        older_profile = dataclasses.replace(profile, intervals={**profile.intervals, IntervalType.DAY: older})
        insight = Insight.objects.create(team=self.team, saved=True, query=_trends(interval="day"))
        trained_at = datetime(2026, 10, 20, 0, 30, tzinfo=UTC)
        with patch(
            f"products.signals.backend.anomaly_scores.config.{'AI_JUDGE_PROFILE' if judged else 'DEFAULT_PROFILE'}",
            older_profile,
        ):
            trained = self._train(insight, trained_at, ai_judge)
        older_key = AnomalyScoringState.objects.for_team(self.team.id).get(insight_id=insight.id).artifact_key
        scored_at = trained_at + timedelta(days=2)
        config = dataclasses.replace(parse_config(_SPLIT_PAYLOAD), ai_judge=ai_judge)

        plan = plan_run(insight, self.team, load_state(self.team, insight, ai_judge), config, scored_at)
        _result, scored = self._run(insight, self._score_pick(insight, trained), scored_at, self.values[-6:], ai_judge)
        scored_pick_event = self.pick_event
        retrained = self._train(insight, trained_at + timedelta(days=3), ai_judge)

        assert (plan.run, plan.stale_model) == (ScoringRun.TRAIN, True)
        assert {
            (event["properties"]["$anomaly_run"], event["properties"]["$anomaly_detector_version"])
            for event in [*trained, *scored, *retrained]
        } == {
            ("train", detector_version(older, artifacts=True)),
            ("score", detector_version(older, artifacts=True)),
            ("train", detector_version(current, artifacts=True)),
        }
        assert scored_pick_event["model_detector_version"] == detector_version(local_scoring(older), artifacts=True)
        assert (
            list(self.blobs)
            == [AnomalyScoringState.objects.for_team(self.team.id).get(insight_id=insight.id).artifact_key]
            != [older_key]
        )

    @parameterized.expand([("onto_the_judge", False, True), ("off_the_judge", True, False)])
    def test_a_model_trained_under_one_profile_scores_under_the_other(
        self, _name: str, judged_before: bool, judged_after: bool
    ) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        judge = {True: AIJudgeConfig(team_ids=(self.team.id,)), False: NO_AI_JUDGE}
        insight = Insight.objects.create(team=self.team, saved=True, query=_trends(interval="day"))
        trained_at = datetime(2026, 10, 20, 0, 30, tzinfo=UTC)
        trained = self._train(insight, trained_at, judge[judged_before])
        scored_at = trained_at + timedelta(days=2)
        config = dataclasses.replace(parse_config(_SPLIT_PAYLOAD), ai_judge=judge[judged_after])

        plan = plan_run(insight, self.team, load_state(self.team, insight, config.ai_judge), config, scored_at)
        _result, scored = self._run(
            insight, self._score_pick(insight, trained), scored_at, self.values[-6:], config.ai_judge
        )

        profile = AI_JUDGE_PROFILE if judged_after else DEFAULT_PROFILE
        assert plan.run == ScoringRun.SCORE
        assert {
            (
                event["properties"]["$anomaly_run"],
                event["properties"]["$anomaly_profile"],
                event["properties"]["$anomaly_detector_version"],
                event["properties"]["$anomaly_model_id"],
            )
            for event in scored
        } == {
            (
                "score",
                profile.name,
                detector_version(interval_scoring(profile, IntervalType.DAY), artifacts=True),
                trained[-1]["properties"]["$anomaly_model_id"],
            )
        }
        assert AnomalyScoringState.objects.for_team(self.team.id).filter(insight_id=insight.id).count() == 1


_SPLIT_PAYLOAD = {"enabled": True, "organization_ids": [ORGANIZATION_ID], "train_score_split": True}


class TestEligibleTeams(BaseTest):
    @parameterized.expand(
        [
            ("every_team_of_the_organization", [], [], False, None, {"main", "second"}),
            ("allowlist", ["main"], [], False, None, {"main"}),
            ("skip_list", [], ["main"], False, None, {"second"}),
            ("quota_limited", [], [], True, None, {"main"}),
            ("turned_off_in_settings", [], [], False, False, {"main"}),
            ("left_on_in_settings", [], [], False, True, {"main", "second"}),
            ("settings_cannot_enroll_a_skipped_team", [], ["second"], False, True, {"main"}),
        ]
    )
    def test_only_allowed_teams_under_their_event_quota_are_scored(
        self,
        _name: str,
        allow: list[str],
        skip: list[str],
        second_limited: bool,
        second_setting: bool | None,
        expected: set[str],
    ) -> None:
        teams = {"main": self.team, "second": Team.objects.create(organization=self.organization, name="second")}
        for team in teams.values():
            _enable_analytics_source(team)
        if second_setting is not None:
            SignalTeamConfig.objects.create(team=teams["second"], anomaly_scoring_enabled=second_setting)
        other = Organization.objects.create(name="other")
        Team.objects.create(organization=other, name="other")
        config = AnomalyScoringConfig(
            enabled=True,
            organization_ids=(str(self.organization.id),),
            allow_team_ids=tuple(teams[name].id for name in allow),
            skip_team_ids=tuple(teams[name].id for name in skip),
        )
        limited = [teams["second"].api_token] if second_limited else []

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=limited):
            eligible = {team.id for team in eligible_teams(config)}

        assert eligible == {teams[name].id for name in expected}

    @parameterized.expand(
        [
            # name, listed, percentage, denied, skipped, allow_other, source, enrolled
            ("listed", True, 0.0, False, False, False, "analytics", True),
            ("listed_without_source", True, 0.0, False, False, False, None, False),
            ("listed_with_another_source", True, 0.0, False, False, False, "other", False),
            ("listed_with_analytics_off", True, 0.0, False, False, False, "analytics_off", False),
            ("listed_and_denied", True, 0.0, True, False, False, "analytics", False),
            ("rollout", False, 100.0, False, False, False, "analytics", True),
            ("rollout_without_source", False, 100.0, False, False, False, None, False),
            ("rollout_with_another_source", False, 100.0, False, False, False, "other", False),
            ("rollout_with_analytics_off", False, 100.0, False, False, False, "analytics_off", False),
            ("rollout_at_zero", False, 0.0, False, False, False, "analytics", False),
            ("rollout_denied", False, 100.0, True, False, False, "analytics", False),
            ("rollout_team_skipped", False, 100.0, False, True, False, "analytics", False),
            ("rollout_ignores_the_allowlist", False, 100.0, False, False, True, "analytics", True),
        ]
    )
    def test_enrollment_by_list_and_rollout(
        self,
        _name: str,
        listed: bool,
        percentage: float,
        denied: bool,
        skipped: bool,
        allow_other: bool,
        source: str | None,
        enrolled: bool,
    ) -> None:
        other = Team.objects.create(organization=Organization.objects.create(name="other"), name="other")
        own_organization = (str(self.organization.id),)
        config = AnomalyScoringConfig(
            enabled=True,
            organization_ids=own_organization if listed else (),
            self_driving_organization_percentage=percentage,
            deny_organization_ids=own_organization if denied else (),
            skip_team_ids=(self.team.id,) if skipped else (),
            allow_team_ids=(other.id,) if allow_other else (),
        )
        if source == "other":
            SignalSourceConfig.objects.create(
                team=self.team, source_product="error_tracking", source_type="issue_created", enabled=True
            )
        elif source is not None:
            _enable_analytics_source(self.team, enabled=source == "analytics")

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            eligible = {team.id for team in eligible_teams(config)}

        assert covers_team(config, Team.objects.get(id=self.team.id)) is enrolled
        assert (self.team.id in eligible) is enrolled
        assert other.id not in eligible

    def test_rollout_skips_a_team_that_turned_scoring_off(self) -> None:
        _enable_analytics_source(self.team)
        SignalTeamConfig.objects.create(team=self.team, anomaly_scoring_enabled=False)
        config = AnomalyScoringConfig(enabled=True, self_driving_organization_percentage=100.0)

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            assert self.team.id not in {team.id for team in eligible_teams(config)}


_DEFAULT_INTERVALS = (IntervalType.DAY, IntervalType.WEEK, IntervalType.MONTH)
_LONG_AGO = NOW - timedelta(days=91)


class TestActiveInsights(BaseTest):
    @time_machine.travel(NOW, tick=False)
    def test_only_time_series_trends_with_a_scored_interval_are_eligible(self) -> None:
        insights = {
            name: Insight.objects.create(team=self.team, name=name, query=query)
            for name, query in {
                "day": _trends(interval="day"),
                "week": _trends(interval="week"),
                "default_interval": _trends(),
                "hourly": _trends(interval="hour"),
                "funnel": {"kind": "InsightVizNode", "source": {"kind": "FunnelsQuery", "series": []}},
                "bold_number": _trends(interval="day", trendsFilter={"display": "BoldNumber"}),
                "cumulative": _trends(interval="day", trendsFilter={"display": "ActionsLineGraphCumulative"}),
            }.items()
        }

        active = active_insights([self.team.id], _DEFAULT_INTERVALS, NOW, 90)

        names = {insight.id: name for name, insight in insights.items()}
        assert {(names[insight.insight_id], insight.interval) for insight in active} == {
            ("day", IntervalType.DAY),
            ("week", IntervalType.WEEK),
            ("default_interval", IntervalType.DAY),
        }

    @parameterized.expand(
        [
            ("viewed", {ActivityReason.VIEWED}),
            ("viewed_anonymously", set()),
            ("viewed_before_the_window", set()),
            ("on_an_accessed_dashboard", {ActivityReason.DASHBOARD_ACCESSED}),
            ("on_a_dashboard_nobody_opened", set()),
            ("on_a_dashboard_opened_before_the_window", set()),
            ("hidden_tile_on_an_accessed_dashboard", set()),
            ("enabled_alert", {ActivityReason.ENABLED_ALERT}),
            ("disabled_alert", set()),
            ("subscription", {ActivityReason.ACTIVE_SUBSCRIPTION}),
            ("dashboard_subscription", {ActivityReason.ACTIVE_SUBSCRIPTION}),
            ("disabled_subscription", set()),
            ("edited", {ActivityReason.EDITED}),
            ("viewed_and_edited", {ActivityReason.VIEWED, ActivityReason.EDITED}),
        ]
    )
    @time_machine.travel(NOW, tick=False)
    def test_an_insight_is_active_only_with_a_signal_in_the_window(
        self, signal: str, expected: set[ActivityReason]
    ) -> None:
        insight = Insight.objects.create(team=self.team, name="insight", query=_trends(interval="day"))
        Insight.objects.filter(id=insight.id).update(last_modified_at=_LONG_AGO)
        dashboard = Dashboard.objects.create(team=self.team, name="Main", last_accessed_at=NOW - timedelta(days=1))

        if signal in ("viewed", "viewed_and_edited"):
            record_insight_view(insight_id=insight.id, team_id=self.team.id, user_id=self.user.id)
        elif signal == "viewed_anonymously":
            record_insight_view(insight_id=insight.id, team_id=self.team.id, user_id=None)
        elif signal == "viewed_before_the_window":
            with time_machine.travel(_LONG_AGO, tick=False):
                record_insight_view(insight_id=insight.id, team_id=self.team.id, user_id=self.user.id)
        elif signal == "on_an_accessed_dashboard":
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        elif signal in ("on_a_dashboard_nobody_opened", "on_a_dashboard_opened_before_the_window"):
            dashboard.last_accessed_at = None if signal == "on_a_dashboard_nobody_opened" else _LONG_AGO
            dashboard.save(update_fields=["last_accessed_at"])
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        elif signal == "hidden_tile_on_an_accessed_dashboard":
            DashboardTile.objects.create(dashboard=dashboard, insight=insight, deleted=True)
        elif signal in ("enabled_alert", "disabled_alert"):
            AlertConfiguration.objects.create(
                team=self.team, insight=insight, name="alert", enabled=signal == "enabled_alert"
            )
        elif signal in ("subscription", "disabled_subscription"):
            create_subscription(team_id=self.team.id, insight_id=insight.id, enabled=signal == "subscription")
        elif signal == "dashboard_subscription":
            dashboard.last_accessed_at = None
            dashboard.save(update_fields=["last_accessed_at"])
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
            create_subscription(team_id=self.team.id, dashboard_id=dashboard.id)
        if signal in ("edited", "viewed_and_edited"):
            Insight.objects.filter(id=insight.id).update(last_modified_at=NOW - timedelta(days=1))

        active = active_insights([self.team.id], _DEFAULT_INTERVALS, NOW, 90)

        assert {insight.insight_id: set(insight.reasons) for insight in active} == (
            {insight.id: expected} if expected else {}
        )

    def test_an_insight_drops_out_when_its_signal_ages_out_and_comes_back_with_a_new_one(self) -> None:
        insight = Insight.objects.create(team=self.team, name="insight", query=_trends(interval="day"))
        Insight.objects.filter(id=insight.id).update(last_modified_at=_LONG_AGO)
        with time_machine.travel(NOW - timedelta(days=29), tick=False):
            record_insight_view(insight_id=insight.id, team_id=self.team.id, user_id=self.user.id)

        assert [active.insight_id for active in active_insights([self.team.id], _DEFAULT_INTERVALS, NOW, 30)] == [
            insight.id
        ]
        later = NOW + timedelta(days=2)
        assert active_insights([self.team.id], _DEFAULT_INTERVALS, later, 30) == []

        with time_machine.travel(later, tick=False):
            record_insight_view(insight_id=insight.id, team_id=self.team.id, user_id=self.user.id)

        assert [active.insight_id for active in active_insights([self.team.id], _DEFAULT_INTERVALS, later, 30)] == [
            insight.id
        ]


class TestDueList(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        _enable_analytics_source(self.team)

    def _config(self, *team_ids: int) -> AnomalyScoringConfig:
        return AnomalyScoringConfig(
            enabled=True,
            organization_ids=(str(self.organization.id),),
            allow_team_ids=team_ids or (self.team.id,),
            due_list=True,
        )

    def _row(self, insight: Insight, next_due_at: datetime, watermarks: dict[str, datetime]) -> None:
        AnomalyScoringDueInsight.all_teams.create(
            team_id=insight.team_id,
            insight_id=insight.id,
            interval="day",
            next_due_at=next_due_at,
            refreshed_at=NOW,
            series_scored_through={key: bucket.isoformat() for key, bucket in watermarks.items()},
        )

    @time_machine.travel(NOW, tick=False)
    def test_the_tick_picks_due_rows_only_and_sends_no_clickhouse_query(self) -> None:
        today = NOW.replace(hour=0)
        due = Insight.objects.create(team=self.team, name="due", query=_trends(interval="day"))
        waiting = Insight.objects.create(team=self.team, name="waiting", query=_trends(interval="day"))
        watermarks = {"a": today - timedelta(days=6), "b": today - timedelta(days=3)}
        self._row(due, NOW - timedelta(hours=1), watermarks)
        self._row(waiting, NOW + timedelta(hours=1), {})
        cache.delete_many(
            [
                _cooldown_key(due.id),
                _cooldown_key(waiting.id),
                _fleet_budget_key(NOW),
                _project_budget_key(self.team.id, NOW),
            ]
        )

        with (
            patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]),
            patch("products.signals.backend.anomaly_scores.queue.scored_buckets", side_effect=AssertionError),
        ):
            selection = select_insights(self._config(), SelectionConfig(weighting=Weighting.UNIFORM), NOW, limit=10)

        assert [(pick.insight_id, pick.scored_through) for pick in selection.picks] == [(due.id, watermarks)]
        assert (selection.active, selection.due_insights, selection.oldest_due_seconds) == (2, 1, 3600)

    @time_machine.travel(NOW, tick=False)
    def test_the_selection_counts_the_enrolled_teams_that_score_with_the_judge(self) -> None:
        judged = Team.objects.create(organization=self.organization, name="judged")
        skipped = Team.objects.create(organization=self.organization, name="skipped")
        for team in (judged, skipped):
            _enable_analytics_source(team)
        config = dataclasses.replace(
            self._config(self.team.id, judged.id, skipped.id),
            ai_judge=AIJudgeConfig(team_ids=(judged.id, skipped.id), skip_team_ids=(skipped.id,)),
        )

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            selection = select_insights(config, SelectionConfig(weighting=Weighting.UNIFORM), NOW)

        assert (selection.enrolled_teams, selection.ai_judge_teams) == (3, 1)

    @time_machine.travel(NOW, tick=False)
    def test_a_train_backlog_larger_than_the_read_leaves_room_for_scored_rows(self) -> None:
        today = NOW.replace(hour=0)
        never_scored = [
            Insight.objects.create(team=self.team, name=f"never_scored_{index}", query=_trends(interval="day"))
            for index in range(3)
        ]
        for index, insight in enumerate(never_scored):
            self._row(insight, NOW - timedelta(days=10 - index), {})
        scored = Insight.objects.create(team=self.team, name="scored", query=_trends(interval="day"))
        self._row(scored, NOW - timedelta(hours=1), {"a": today - timedelta(days=1)})

        with (
            patch("products.signals.backend.anomaly_scores.queue._MAX_DUE_ROWS", 3),
            patch("products.signals.backend.anomaly_scores.queue._MAX_NEVER_SCORED_DUE_ROWS", 2),
        ):
            due_list = load_due_list([self.team.id], (IntervalType.DAY,), NOW)

        assert [insight.insight_id for insight in due_list.insights] == [
            never_scored[0].id,
            never_scored[1].id,
            scored.id,
        ]
        assert due_list.oldest_due_seconds == 10 * 24 * 3600

    @parameterized.expand(
        [
            ("no_blob", lambda state: dataclasses.replace(state, artifact_key="")),
            ("no_series", lambda state: dataclasses.replace(state, series_keys=())),
            ("no_scored_bucket", lambda state: dataclasses.replace(state, scored_through=None)),
            (
                "older_fit_version",
                lambda state: dataclasses.replace(
                    state, identity=dataclasses.replace(state.identity, detector_version="older-fit")
                ),
            ),
            ("past_model_age", lambda state: dataclasses.replace(state, trained_at=NOW - timedelta(days=60))),
        ]
    )
    @time_machine.travel(NOW, tick=False)
    def test_a_hard_train_backlog_larger_than_the_read_leaves_room_for_score_ready_rows(
        self, _name: str, make_hard: Callable[[TrainedState], TrainedState]
    ) -> None:
        self.team.timezone = "UTC"
        self.team.save()
        config = dataclasses.replace(self._config(), train_score_split=True)
        today = NOW.replace(hour=0)
        scoring = interval_scoring(DEFAULT_PROFILE, IntervalType.DAY)

        def trained(name: str, due: datetime, hard: bool) -> Insight:
            insight = Insight.objects.create(team=self.team, name=name, query=_trends(interval="day"))
            state = TrainedState(
                identity=state_identity(trends_query_for(insight, DEFAULT_PROFILE), scoring, self.team, config.limits),
                trained_at=NOW - timedelta(days=1),
                scored_through=today - timedelta(days=2),
                series_keys=("a",),
                artifact_key=f"anomaly_models/{insight.id}",
                scoring=local_scoring(scoring),
            )
            save_state(self.team, insight.id, DEFAULT_PROFILE.name, make_hard(state) if hard else state)
            self._row(insight, due, {"a": today - timedelta(days=2)})
            cache.delete(_cooldown_key(insight.id))
            return insight

        for index in range(3):
            trained(f"hard_{index}", NOW - timedelta(days=10 - index), hard=True)
        ready = trained("ready", NOW - timedelta(hours=1), hard=False)
        for kind in ScoringRun:
            cache.delete_many([_fleet_budget_key(NOW, kind), _project_budget_key(self.team.id, NOW, kind)])

        with (
            patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]),
            patch("products.signals.backend.anomaly_scores.queue._MAX_DUE_ROWS", 2),
        ):
            with self.assertNumQueries(10):
                load_due_list([self.team.id], (IntervalType.DAY,), NOW)
            selection = select_insights(config, SelectionConfig(weighting=Weighting.UNIFORM), NOW)

        assert [pick.insight_id for pick in selection.picks if pick.run == ScoringRun.SCORE] == [ready.id]
        assert selection.picked_score == 1
        assert selection.scored_due == ScoredDueBacklog(
            score_ready=1,
            score_ready_oldest_due_seconds=3600,
            needs_train=3,
            needs_train_oldest_due_seconds=10 * 24 * 3600,
        )

    @time_machine.travel(NOW, tick=False)
    def test_the_refresh_counts_the_train_backlog_of_the_whole_due_list(self) -> None:
        self.team.timezone = "UTC"
        self.team.save()
        config = dataclasses.replace(self._config(), train_score_split=True)
        today = NOW.replace(hour=0)
        current = interval_scoring(DEFAULT_PROFILE, IntervalType.DAY)
        older = dataclasses.replace(current, detector={**current.detector, "threshold": 0.9})
        models: dict[str, tuple[IntervalScoring, str | None, int, int]] = {
            "fresh": (current, None, 1, 2),
            "past_train_every": (current, None, 10, 2),
            "behind_more_than_one_visit": (current, None, 1, 40),
            "older_settings": (older, None, 1, 2),
            "older_fit_version": (current, "older-fit", 1, 2),
            "past_model_age": (current, None, 60, 2),
        }
        for name, (scoring, version, trained_days_ago, scored_days_ago) in models.items():
            insight = Insight.objects.create(team=self.team, name=name, query=_trends(interval="day"))
            identity = state_identity(trends_query_for(insight, DEFAULT_PROFILE), scoring, self.team, config.limits)
            save_state(
                self.team,
                insight.id,
                DEFAULT_PROFILE.name,
                TrainedState(
                    identity=identity if version is None else dataclasses.replace(identity, detector_version=version),
                    trained_at=NOW - timedelta(days=trained_days_ago),
                    scored_through=today - timedelta(days=scored_days_ago),
                    series_keys=("a",),
                    artifact_key=f"anomaly_models/{insight.id}",
                    scoring=local_scoring(scoring),
                ),
            )
            # A row that is not due yet still waits for its train step, so the count does not read `next_due_at`.
            self._row(insight, NOW + timedelta(hours=6), {"a": today - timedelta(days=scored_days_ago)})
        never_scored = Insight.objects.create(team=self.team, name="never_scored", query=_trends(interval="day"))
        self._row(never_scored, NOW - timedelta(days=3), {})
        cache.set(f"signals:anomaly_scores:due_list_refreshed:{self.team.id}", NOW.timestamp())
        self.addCleanup(cache.delete, f"signals:anomaly_scores:due_list_refreshed:{self.team.id}")

        with self.assertNumQueries(2):
            count_train_backlog([self.team.id], config, NOW)
        capture = MagicMock()
        with (
            patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]),
            patch("products.signals.backend.anomaly_scores.refresh.read_config", return_value=config),
            patch("products.signals.backend.anomaly_scores.refresh.ph_background_capture", return_value=capture),
        ):
            result = run_refresh(NOW)

        assert result.teams_refreshed == 0
        [event] = [
            call.kwargs for call in capture.call_args_list if call.kwargs["event"] == "anomaly scoring due list refresh"
        ]
        assert {
            key: event["properties"][key]
            for key in (
                "due_list_rows",
                "stored_models",
                "older_detector_version_models",
                "train_backlog_hard",
                "train_backlog_soft",
            )
        } == {
            "due_list_rows": 7,
            "stored_models": 6,
            "older_detector_version_models": 2,
            "train_backlog_hard": 3,
            "train_backlog_soft": 3,
        }

    @parameterized.expand([("per_project_cap", 10, [1, 2], [0, 1]), ("fleet_cap", 2, [2], [0])])
    @time_machine.travel(NOW, tick=False)
    def test_one_project_backlog_cannot_fill_the_never_scored_read(
        self, _name: str, fleet_cap: int, large_read: list[int], small_read: list[int]
    ) -> None:
        small_team = Team.objects.create(organization=self.organization, name="Small")

        def rows(team: Team, due: datetime, viewers: list[int]) -> list[int]:
            ids = []
            for index, count in enumerate(viewers):
                insight = Insight.objects.create(team=team, name=f"{team.name}_{index}", query=_trends(interval="day"))
                AnomalyScoringDueInsight.all_teams.create(
                    team_id=team.id,
                    insight_id=insight.id,
                    interval="day",
                    next_due_at=due,
                    refreshed_at=NOW,
                    viewers=count,
                )
                ids.append(insight.id)
            return ids

        large = rows(self.team, NOW - timedelta(days=10), [0, 5, 9, 1])
        small = rows(small_team, NOW - timedelta(days=1), [0, 0])

        with (
            patch("products.signals.backend.anomaly_scores.queue._MAX_NEVER_SCORED_DUE_ROWS", fleet_cap),
            patch("products.signals.backend.anomaly_scores.queue._MAX_NEVER_SCORED_DUE_ROWS_PER_TEAM", 2),
        ):
            due_list = load_due_list([self.team.id, small_team.id], (IntervalType.DAY,), NOW, first_train_lane=False)

        read = [*(large[index] for index in large_read), *(small[index] for index in small_read)]
        assert [insight.insight_id for insight in due_list.insights] == read
        assert (due_list.never_scored_due, due_list.due_unread) == (6, 6 - len(read))

    @parameterized.expand([("lane_on", 1, True), ("lane_off", 0, False)])
    @time_machine.travel(NOW, tick=False)
    def test_a_new_project_trains_before_the_never_scored_backlog_of_an_older_project(
        self, _name: str, lane_slots: int, new_project_first: bool
    ) -> None:
        new_team = Team.objects.create(organization=self.organization, name="New")
        _enable_analytics_source(new_team)
        today = NOW.replace(hour=0)
        trained = Insight.objects.create(team=self.team, name="trained", query=_trends(interval="day"))
        self._row(trained, NOW + timedelta(hours=6), {"a": today - timedelta(days=1)})
        backlog = [
            Insight.objects.create(team=self.team, name=f"backlog_{index}", query=_trends(interval="day"))
            for index in range(3)
        ]
        for index, insight in enumerate(backlog):
            self._row(insight, NOW - timedelta(days=10 - index), {})
        new_insight = Insight.objects.create(team=new_team, name="new", query=_trends(interval="day"))
        self._row(new_insight, NOW, {})
        insights = [trained, *backlog, new_insight]
        cache.delete_many(
            [
                *(_cooldown_key(insight.id) for insight in insights),
                _fleet_budget_key(NOW),
                *(_project_budget_key(team_id, NOW) for team_id in (self.team.id, new_team.id)),
            ]
        )
        config = dataclasses.replace(
            self._config(self.team.id, new_team.id), max_insights_per_tick=1, first_train_insights_per_tick=lane_slots
        )

        with (
            patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]),
            patch("products.signals.backend.anomaly_scores.queue._MAX_NEVER_SCORED_DUE_ROWS", 1),
        ):
            selection = select_insights(config, SelectionConfig(weighting=Weighting.UNIFORM), NOW)

        [pick] = selection.picks
        assert (pick.insight_id == new_insight.id, pick.first_train) == (new_project_first, new_project_first)
        assert selection.first_train == FirstTrainReport(
            waiting_teams=1, picked=int(new_project_first), never_scored_due=4
        )

    @time_machine.travel(NOW, tick=False)
    def test_the_first_trained_daily_model_of_a_project_sends_one_first_train_event(self) -> None:
        insight = Insight.objects.create(team=self.team, name="first", query=_trends(interval="day"))
        self._row(insight, NOW, {})
        cache.delete_many([_cooldown_key(insight.id), _first_train_key(self.team.id)])
        self.addCleanup(cache.delete, _first_train_key(self.team.id))
        source_enabled_at = SignalSourceConfig.objects.get(team=self.team).created_at
        # The first pre-check found no scores yet and skipped, and the coordinator stamped the anchor.
        scout = SignalScoutConfig.all_teams.create(team=self.team, skill_name=ANOMALY_SCOUT_SKILL, last_run_at=NOW)
        tick = "products.signals.backend.anomaly_scores.tick"
        capture = MagicMock()
        pick = InsightPick(
            team_id=self.team.id, insight_id=insight.id, scored_through={}, interval=IntervalType.DAY, first_train=True
        )

        with (
            patch(f"{tick}.ph_background_capture", return_value=capture),
            patch(f"{tick}.emit"),
            patch(
                f"{tick}.score_insight", return_value=_scores(_series("a", [NOW.replace(hour=0) - timedelta(days=1)]))
            ),
        ):
            for _ in range(2):
                run_insight(ScoreInsightInput(pick=pick), NOW)

        [event] = [
            call.kwargs for call in capture.call_args_list if call.kwargs["event"] == "anomaly scoring first train"
        ]
        assert {
            key: event["properties"][key]
            for key in (
                "team_id",
                "insight_id",
                "seconds_since_source_enabled",
                "seconds_since_listed",
                "scout_made_due",
            )
        } == {
            "team_id": self.team.id,
            "insight_id": insight.id,
            "seconds_since_source_enabled": round((NOW - source_enabled_at).total_seconds()),
            "seconds_since_listed": 0,
            "scout_made_due": True,
        }
        scout.refresh_from_db()
        assert scout.last_run_at is not None and scout.last_run_at < NOW

    @parameterized.expand([("one_shard", 1, 1), ("three_shards", 3, 3)])
    @time_machine.travel(NOW, tick=False)
    def test_the_pick_cap_applies_to_each_shard(self, _name: str, shards: int, picked: int) -> None:
        insights = [
            Insight.objects.create(team=self.team, name=f"due_{index}", query=_trends(interval="day"))
            for index in range(4)
        ]
        for insight in insights:
            self._row(insight, NOW - timedelta(hours=1), {})
        cache.delete_many(
            [
                *(_cooldown_key(insight.id) for insight in insights),
                _fleet_budget_key(NOW),
                _project_budget_key(self.team.id, NOW),
            ]
        )
        config = dataclasses.replace(self._config(), max_insights_per_tick=1, shards=shards)

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            selection = select_insights(config, SelectionConfig(weighting=Weighting.UNIFORM), NOW)

        assert len(selection.picks) == picked

    @time_machine.travel(NOW, tick=False)
    def test_a_scored_pick_keeps_the_watermark_of_a_series_that_it_did_not_return(self) -> None:
        today = NOW.replace(hour=0)
        insight = Insight.objects.create(team=self.team, name="breakdown", query=_trends(interval="day"))
        self._row(insight, NOW, {"gone": today - timedelta(days=5), "kept": today - timedelta(days=2)})

        record_scored(self.team, insight.id, {"kept": today - timedelta(days=1)}, NOW, DEFAULT_LIMITS)

        row = AnomalyScoringDueInsight.all_teams.get(team_id=self.team.id, insight_id=insight.id)
        assert row.series_scored_through == {
            "gone": (today - timedelta(days=5)).isoformat(),
            "kept": (today - timedelta(days=1)).isoformat(),
        }
        # Today's bucket completes at midnight, and the insight is due in its slot after that.
        assert row.next_due_at >= today + timedelta(days=1)

    @time_machine.travel(NOW, tick=False)
    def test_a_failed_pick_moves_its_row_past_the_cooldown(self) -> None:
        insight = Insight.objects.create(team=self.team, name="slow", query=_trends(interval="day"))
        self._row(insight, NOW, {})
        tick = "products.signals.backend.anomaly_scores.tick"

        with (
            patch(f"{tick}.ph_background_capture"),
            patch(f"{tick}.score_insight", side_effect=ClickHouseQueryTimeOut()),
        ):
            run_insight(
                ScoreInsightInput(
                    pick=InsightPick(
                        team_id=self.team.id, insight_id=insight.id, scored_through={}, interval=IntervalType.DAY
                    )
                ),
                NOW,
            )

        row = AnomalyScoringDueInsight.all_teams.get(team_id=self.team.id, insight_id=insight.id)
        assert row.next_due_at == NOW + SKIP_COOLDOWN

    @parameterized.expand(
        [
            ("waiting_since_days_ago", NOW - timedelta(days=4)),
            ("backed_off_after_an_empty_train", NOW + timedelta(days=3)),
        ]
    )
    @time_machine.travel(NOW, tick=False)
    def test_the_refresh_keeps_the_due_time_of_a_never_scored_row(self, _name: str, next_due_at: datetime) -> None:
        insight = Insight.objects.create(team=self.team, name="never scored", query=_trends(interval="day"))
        self._row(insight, next_due_at, {})

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            refresh_team(self._config(), self.team, NOW)

        row = AnomalyScoringDueInsight.all_teams.get(team_id=self.team.id, insight_id=insight.id)
        assert row.next_due_at == next_due_at
        assert row.refreshed_at == NOW

    @parameterized.expand(
        [
            ("every_interval", None, 90, {"daily", "weekly"}),
            ("one_interval", IntervalType.WEEK, 90, {"weekly"}),
            ("another_window", None, 30, {"daily", "weekly", "after the refresh"}),
        ]
    )
    @time_machine.travel(NOW, tick=False)
    def test_the_search_reads_the_watched_set_that_the_refresh_stored(
        self, _name: str, interval: IntervalType | None, window_days: int, expected: set[str]
    ) -> None:
        insights = [
            Insight.objects.create(team=self.team, name=name, query=_trends(interval=value))
            for name, value in (("daily", "day"), ("weekly", "week"))
        ]
        refresh_team(self._config(), self.team, NOW)
        insights.append(Insight.objects.create(team=self.team, name="after the refresh", query=_trends(interval="day")))
        config = dataclasses.replace(self._config(), active_window_days=window_days)

        watched = watched_insight_ids(self.team, config, (interval,) if interval else config.intervals, NOW)

        assert {insight.name for insight in insights if insight.id in watched} == expected

    @time_machine.travel(NOW, tick=False)
    def test_the_refresh_removes_inactive_insights_and_resumes_with_the_teams_that_waited(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        _enable_analytics_source(other_team)
        active = {
            team.id: Insight.objects.create(team=team, name=team.name, query=_trends(interval="day"))
            for team in (self.team, other_team)
        }
        inactive = Insight.objects.create(team=self.team, name="inactive", query=_trends(interval="day"))
        Insight.objects.filter(id=inactive.id).update(last_modified_at=_LONG_AGO)
        self._row(inactive, NOW, {})
        cache.delete_many(
            [f"signals:anomaly_scores:due_list_refreshed:{team_id}" for team_id in (self.team.id, other_team.id)]
        )
        config = self._config(self.team.id, other_team.id)

        refreshes = []
        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            for later in (NOW, NOW + timedelta(minutes=15), NOW + timedelta(minutes=30)):
                refresh = refresh_due_list(config, later, deadline=0.0)
                refreshes.append((refresh.teams_refreshed, refresh.teams_waiting))

        assert refreshes == [(1, 1), (1, 0), (0, 0)]
        rows = AnomalyScoringDueInsight.all_teams.filter(team_id__in=list(active)).values_list("team_id", "insight_id")
        assert sorted(rows) == sorted((team_id, insight.id) for team_id, insight in active.items())


class TestReadSpend(ClickhouseTestMixin, BaseTest):
    def test_sums_the_scoring_queries_of_the_day_per_team(self) -> None:
        today = NOW.replace(hour=1)
        other_team_id = self.team.id + 1_000_000
        rows = [
            # One distributed train query: the initial row holds the bytes, and every node row holds its CPU.
            (today, self.team.id, "train", 1, 2_000_000, 300, "signals", "alerting", "anomaly_scoring_train"),
            (today, self.team.id, "train", 0, 1_000_000, 0, "signals", "alerting", "anomaly_scoring_train"),
            (today, self.team.id, "score", 1, 500_000, 40, "signals", "alerting", "anomaly_scoring_score"),
            (today, other_team_id, "other_team", 1, 4_000_000, 7, "signals", "alerting", "anomaly_scoring_score"),
            # Not a scoring query: the scored-buckets read, and a query of another product with the same name.
            (today, self.team.id, "buckets", 1, 9_000_000, 9, "signals", "alerting", ""),
            (today, self.team.id, "foreign", 1, 9_000_000, 9, "insights", "alerting", "anomaly_scoring_train"),
            (
                today - timedelta(days=1),
                self.team.id,
                "yesterday",
                1,
                9_000_000,
                9,
                "signals",
                "alerting",
                "anomaly_scoring_train",
            ),
        ]
        sync_execute(
            """INSERT INTO sharded_query_log_archive_v3
            (initial_query_start_time, team_id, initial_query_id, is_initial_query,
             ProfileEvents_OSCPUVirtualTimeMicroseconds, read_bytes, lc_product, lc_feature, lc_name) VALUES""",
            rows,
        )

        snapshot = read_spend(NOW)

        # The query log also holds the real queries of other tests.
        assert {team_id: snapshot.teams.get(team_id) for team_id in (self.team.id, other_team_id)} == {
            self.team.id: TeamSpend(cpu_seconds=3.5, read_bytes=340),
            other_team_id: TeamSpend(cpu_seconds=4.0, read_bytes=7),
        }


class TestScoredBuckets(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        _enable_analytics_source(self.team)

    def test_reads_the_newest_scored_bucket_of_each_series(self) -> None:
        def score(insight_id: int, series_key: str, bucket: datetime, source: str = "insight") -> None:
            _create_event(
                team=self.team,
                event="$anomaly_score",
                distinct_id=SCORER_DISTINCT_ID,
                timestamp=bucket,
                properties={
                    "$anomaly_insight_id": insight_id,
                    "$anomaly_series_key": series_key,
                    "$anomaly_source": source,
                },
            )

        score(7, "a", datetime(2026, 10, 18, tzinfo=UTC))
        score(7, "a", datetime(2026, 10, 20, tzinfo=UTC))
        score(7, "b", datetime(2026, 10, 19, tzinfo=UTC))
        score(8, "c", datetime(2026, 10, 21, tzinfo=UTC))
        score(9, "d", datetime(2026, 10, 21, tzinfo=UTC), source="default")
        score(10, "e", datetime(2026, 1, 1, tzinfo=UTC))
        # Any member can capture these: one names an insight of another team, one a bucket in the future.
        score(11, "f", datetime(2026, 10, 21, tzinfo=UTC))
        score(8, "c", datetime(2027, 1, 1, tzinfo=UTC))
        # Inside the window of the other insights, but older than the window of its own interval.
        score(12, "g", datetime(2026, 9, 15, tzinfo=UTC))

        state = scored_buckets(
            self.team,
            {datetime(2026, 9, 1, tzinfo=UTC): {7, 8, 9, 10}, datetime(2026, 10, 1, tzinfo=UTC): {12}},
            now=datetime(2026, 10, 22, tzinfo=UTC),
        )

        assert state == {
            7: {"a": datetime(2026, 10, 20, tzinfo=UTC), "b": datetime(2026, 10, 19, tzinfo=UTC)},
            8: {"c": datetime(2026, 10, 21, tzinfo=UTC)},
        }

    @time_machine.travel(NOW, tick=False)
    def test_select_insights_picks_due_insights_never_scored_first(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Main")
        insights = {
            name: Insight.objects.create(team=self.team, name=name, query=_trends(interval="day"))
            for name in ("never_scored", "stale", "fresh", "past_day_window", "inactive")
        }
        for insight in insights.values():
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
            cache.delete(_cooldown_key(insight.id))
        # Never scored, so it would go first, but nobody opened its dashboard and nobody touched it in the window.
        Insight.objects.filter(id=insights["inactive"].id).update(last_modified_at=_LONG_AGO)
        cache.delete_many([_fleet_budget_key(NOW), _project_budget_key(self.team.id, NOW)])
        today = NOW.replace(hour=0)
        for name, bucket in (
            ("stale", today - timedelta(days=3)),
            ("fresh", today - timedelta(days=1)),
            # Inside the window of a month insight, but older than the window of a day insight.
            ("past_day_window", today - timedelta(days=40)),
        ):
            _create_event(
                team=self.team,
                event="$anomaly_score",
                distinct_id=SCORER_DISTINCT_ID,
                timestamp=bucket,
                properties={
                    "$anomaly_insight_id": insights[name].id,
                    "$anomaly_series_key": name,
                    "$anomaly_source": "insight",
                },
            )
        config = AnomalyScoringConfig(
            enabled=True, organization_ids=(str(self.organization.id),), allow_team_ids=(self.team.id,)
        )

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            selection = select_insights(config, SelectionConfig(weighting=Weighting.UNIFORM), NOW, limit=10)

        picks = {pick.insight_id: pick for pick in selection.picks}
        assert set(picks) == {insights[name].id for name in ("never_scored", "stale", "past_day_window")}
        assert (selection.active, selection.active_reasons) == (
            4,
            {reason.value: 4 if reason == ActivityReason.EDITED else 0 for reason in ActivityReason},
        )
        assert picks[insights["stale"].id].scored_through == {"stale": today - timedelta(days=3)}
        assert picks[insights["past_day_window"].id].scored_through == {}

    @time_machine.travel(NOW, tick=False)
    def test_select_insights_lets_each_project_pick_before_any_project_picks_twice(self) -> None:
        small_team = Team.objects.create(organization=self.organization, name="Small")
        _enable_analytics_source(small_team)
        viewers = [
            User.objects.create_and_join(self.organization, f"viewer{index}@example.com", "password")
            for index in range(5)
        ]
        large_insights = []
        for index in range(3):
            insight = Insight.objects.create(team=self.team, name=f"large_{index}", query=_trends(interval="day"))
            for viewer in viewers:
                record_insight_view(insight_id=insight.id, team_id=self.team.id, user_id=viewer.id)
            large_insights.append(insight)
        small_insight = Insight.objects.create(team=small_team, name="small", query=_trends(interval="day"))
        small_dashboard = Dashboard.objects.create(team=small_team, name="Main")
        DashboardTile.objects.create(dashboard=small_dashboard, insight=small_insight)
        for insight in [*large_insights, small_insight]:
            cache.delete_many([_cooldown_key(insight.id), _too_expensive_key(insight.id)])
        cache.set(_too_expensive_key(small_insight.id), 2)
        self.addCleanup(cache.delete, _too_expensive_key(small_insight.id))
        config = AnomalyScoringConfig(
            enabled=True,
            organization_ids=(str(self.organization.id),),
            allow_team_ids=(self.team.id, small_team.id),
        )

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            selection = select_insights(config, SelectionConfig(weighting=Weighting.WEIGHTED), NOW, limit=2)

        picks = {pick.team_id: pick for pick in selection.picks}
        assert len(selection.picks) == 2 and set(picks) == {self.team.id, small_team.id}
        assert picks[self.team.id].insight_id in {insight.id for insight in large_insights}
        assert picks[small_team.id].insight_id == small_insight.id
        assert [picks[self.team.id].too_expensive, picks[small_team.id].too_expensive] == [0, 2]
        assert selection.candidates == 4
        assert [(team.team_id, team.active, team.active_intervals) for team in selection.census] == [
            (self.team.id, 3, {"day": 3}),
            (small_team.id, 1, {"day": 1}),
        ]

    @parameterized.expand([("query_timeout", ClickHouseQueryTimeOut), ("at_capacity", ClickHouseAtCapacity)])
    @time_machine.travel(NOW, tick=False)
    def test_select_insights_skips_a_project_whose_scored_buckets_query_fails(
        self, _name: str, error: type[Exception]
    ) -> None:
        slow_team = Team.objects.create(organization=self.organization, name="Slow")
        _enable_analytics_source(slow_team)
        dashboards = {team.id: Dashboard.objects.create(team=team, name="Main") for team in (self.team, slow_team)}
        insights = {}
        for team in (self.team, slow_team):
            insight = Insight.objects.create(team=team, name=team.name, query=_trends(interval="day"))
            DashboardTile.objects.create(dashboard=dashboards[team.id], insight=insight)
            cache.delete(_cooldown_key(insight.id))
            insights[team.id] = insight
        cache.delete_many(
            [_fleet_budget_key(NOW), *(_project_budget_key(team_id, NOW) for team_id in (self.team.id, slow_team.id))]
        )
        config = AnomalyScoringConfig(
            enabled=True,
            organization_ids=(str(self.organization.id),),
            allow_team_ids=(self.team.id, slow_team.id),
        )

        def buckets(team: Team, *args: Any) -> dict[int, dict[str, datetime]]:
            if team.id == slow_team.id:
                raise error()
            return scored_buckets(team, *args)

        with (
            patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]),
            patch("products.signals.backend.anomaly_scores.queue.scored_buckets", side_effect=buckets),
        ):
            selection = select_insights(config, SelectionConfig(weighting=Weighting.UNIFORM), NOW, limit=10)

        assert [pick.insight_id for pick in selection.picks] == [insights[self.team.id].id]
        assert (selection.teams_planned, selection.teams_skipped) == (1, 1)

    @time_machine.travel(NOW, tick=False)
    def test_select_insights_skips_a_project_over_its_cpu_limit(self) -> None:
        heavy_team = Team.objects.create(organization=self.organization, name="Heavy")
        _enable_analytics_source(heavy_team)
        insights = {}
        for team in (self.team, heavy_team):
            insight = Insight.objects.create(team=team, name=team.name, query=_trends(interval="day"))
            DashboardTile.objects.create(dashboard=Dashboard.objects.create(team=team, name="Main"), insight=insight)
            cache.delete_many([_cooldown_key(insight.id), _team_loaded_key(team.id)])
            insights[team.id] = insight.id
        cache.delete_many(
            [_CACHE_KEY, _fleet_budget_key(NOW), *(_project_budget_key(team_id, NOW) for team_id in insights)]
        )
        config = AnomalyScoringConfig(
            enabled=True,
            organization_ids=(str(self.organization.id),),
            allow_team_ids=(self.team.id, heavy_team.id),
            max_cpu_seconds_per_project_per_day=60,
        )
        spend = SpendSnapshot(
            day=NOW.date(),
            read_at=NOW,
            teams={
                heavy_team.id: TeamSpend(cpu_seconds=61.0, read_bytes=1),
                self.team.id: TeamSpend(cpu_seconds=1.0, read_bytes=1),
            },
        )

        with (
            patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]),
            patch("products.signals.backend.anomaly_scores.spend.read_spend", return_value=spend),
        ):
            selection = select_insights(config, SelectionConfig(weighting=Weighting.UNIFORM), NOW, limit=10)

        assert [pick.insight_id for pick in selection.picks] == [insights[self.team.id]]
        assert selection.cpu is not None
        assert (selection.cpu.status, selection.cpu.teams_over_limit, selection.cpu.train_skipped) == (
            SpendStatus.FRESH,
            1,
            1,
        )

    @time_machine.travel(NOW, tick=False)
    def test_a_plan_past_its_deadline_loads_one_team_and_the_next_plan_starts_from_another(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        _enable_analytics_source(other_team)
        insights = {}
        for team in (self.team, other_team):
            insight = Insight.objects.create(team=team, name=team.name, query=_trends(interval="day"))
            DashboardTile.objects.create(dashboard=Dashboard.objects.create(team=team, name="Main"), insight=insight)
            cache.delete_many([_cooldown_key(insight.id), _team_loaded_key(team.id)])
            insights[team.id] = insight.id
        config = AnomalyScoringConfig(
            enabled=True,
            organization_ids=(str(self.organization.id),),
            allow_team_ids=(self.team.id, other_team.id),
        )

        picked: list[list[int]] = []
        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            for later in (NOW, NOW + timedelta(minutes=5)):
                cache.delete_many(
                    [_fleet_budget_key(later), *(_project_budget_key(team_id, later) for team_id in insights)]
                )
                selection = select_insights(
                    config, SelectionConfig(weighting=Weighting.UNIFORM), later, limit=10, deadline=0.0
                )
                assert (selection.teams_planned, selection.teams_skipped) == (1, 1)
                picked.append([pick.insight_id for pick in selection.picks])

        assert sorted(insight_id for picks in picked for insight_id in picks) == sorted(insights.values())

    @parameterized.expand([("cap_one", 1, ["most_overdue"]), ("cap_two", 2, ["most_overdue", "popular"])])
    @time_machine.travel(NOW, tick=False)
    def test_the_score_pass_picks_trained_insights_most_overdue_first_with_the_train_budget_spent(
        self, _name: str, score_cap: int, expected: list[str]
    ) -> None:
        self.team.timezone = "UTC"
        self.team.save()
        dashboard = Dashboard.objects.create(team=self.team, name="Main")
        insights = {
            name: Insight.objects.create(team=self.team, name=name, query=_trends(interval="day"))
            for name in ("most_overdue", "popular", "untrained")
        }
        for insight in insights.values():
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
            cache.delete(_cooldown_key(insight.id))
        for viewer_index in range(5):
            viewer = User.objects.create_and_join(self.organization, f"viewer{viewer_index}@example.com", "password")
            record_insight_view(insight_id=insights["popular"].id, team_id=self.team.id, user_id=viewer.id)
        config = parse_config(
            {
                **_SPLIT_PAYLOAD,
                "organization_ids": [str(self.organization.id)],
                "allow_team_ids": [self.team.id],
                "max_score_insights_per_tick": score_cap,
            }
        )
        today = NOW.replace(hour=0)
        for name, scored_through in (
            ("most_overdue", today - timedelta(days=4)),
            ("popular", today - timedelta(days=2)),
        ):
            insight = insights[name]
            query = trends_query_for(insight, DEFAULT_PROFILE)
            identity = state_identity(
                query, interval_scoring(DEFAULT_PROFILE, IntervalType.DAY), self.team, config.limits
            )
            save_state(
                self.team,
                insight.id,
                DEFAULT_PROFILE.name,
                TrainedState(
                    identity=identity,
                    trained_at=NOW - timedelta(days=1),
                    scored_through=scored_through,
                    series_keys=("a",),
                    artifact_key=f"anomaly_models/{insight.id}",
                ),
            )
        for kind in ScoringRun:
            cache.delete_many([_fleet_budget_key(NOW, kind), _project_budget_key(self.team.id, NOW, kind)])
        cache.set(_fleet_budget_key(NOW, ScoringRun.TRAIN), config.max_queries_per_hour)

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            selection = select_insights(config, SelectionConfig(), NOW)

        names = {insight.id: name for name, insight in insights.items()}
        assert [(names[pick.insight_id], pick.run) for pick in selection.picks] == [
            (name, ScoringRun.SCORE) for name in expected
        ]
        assert (selection.picked_score, selection.picked_train) == (len(expected), 0)

    @parameterized.expand(
        [
            ("score_budget_left", False, [("current", ScoringRun.SCORE), ("edited", ScoringRun.TRAIN)]),
            ("score_budget_spent", True, [("edited", ScoringRun.TRAIN)]),
        ]
    )
    @time_machine.travel(NOW, tick=False)
    def test_an_edited_insight_with_a_current_state_goes_to_the_train_pass(
        self, _name: str, score_budget_spent: bool, expected: list[tuple[str, ScoringRun]]
    ) -> None:
        self.team.timezone = "UTC"
        self.team.save()
        dashboard = Dashboard.objects.create(team=self.team, name="Main")
        insights = {
            name: Insight.objects.create(team=self.team, name=name, query=_trends(interval="day"))
            for name in ("edited", "current")
        }
        for insight in insights.values():
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
            cache.delete(_cooldown_key(insight.id))
        config = parse_config(
            {**_SPLIT_PAYLOAD, "organization_ids": [str(self.organization.id)], "allow_team_ids": [self.team.id]}
        )
        today = NOW.replace(hour=0)
        for name, scored_through in (("edited", today - timedelta(days=4)), ("current", today - timedelta(days=2))):
            insight = insights[name]
            identity = state_identity(
                trends_query_for(insight, DEFAULT_PROFILE),
                interval_scoring(DEFAULT_PROFILE, IntervalType.DAY),
                self.team,
                config.limits,
            )
            if name == "edited":
                identity = StateIdentity(
                    interval=identity.interval, detector_version=identity.detector_version, query_hash="before-edit"
                )
            save_state(
                self.team,
                insight.id,
                DEFAULT_PROFILE.name,
                TrainedState(
                    identity=identity,
                    trained_at=NOW - timedelta(days=1),
                    scored_through=scored_through,
                    series_keys=("a",),
                    artifact_key=f"anomaly_models/{insight.id}",
                ),
            )
        for kind in ScoringRun:
            cache.delete_many([_fleet_budget_key(NOW, kind), _project_budget_key(self.team.id, NOW, kind)])
        if score_budget_spent:
            cache.set(_fleet_budget_key(NOW, ScoringRun.SCORE), config.max_score_queries_per_hour)

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            selection = select_insights(config, SelectionConfig(), NOW)

        names = {insight.id: name for name, insight in insights.items()}
        assert [(names[pick.insight_id], pick.run) for pick in selection.picks] == expected

    @parameterized.expand(
        [
            (
                "train_budget_spent",
                True,
                0,
                [("older_settings", ScoringRun.SCORE), ("past_train_every", ScoringRun.SCORE)],
                (2, 2, 2, 1),
            ),
            (
                # The train cap is two, and the model on older settings refits last because it still scores.
                "train_budget_left",
                False,
                0,
                [
                    ("older_settings", ScoringRun.SCORE),
                    ("past_age_ceiling", ScoringRun.TRAIN),
                    ("past_train_every", ScoringRun.TRAIN),
                ],
                (1, 1, 1, 0),
            ),
            (
                "ready_picks_fill_the_score_cap",
                True,
                3,
                [("older_settings", ScoringRun.SCORE), ("ready", ScoringRun.SCORE)],
                (1, 2, 2, 1),
            ),
        ]
    )
    @time_machine.travel(NOW, tick=False)
    def test_a_stale_model_or_one_on_older_settings_keeps_scoring_until_the_train_pass_has_budget_for_it(
        self,
        _name: str,
        train_budget_spent: bool,
        ready_insights: int,
        expected: list[tuple[str, ScoringRun]],
        stale_and_backlog: tuple[int, int, int, int],
    ) -> None:
        self.team.timezone = "UTC"
        self.team.save()
        dashboard = Dashboard.objects.create(team=self.team, name="Main")
        trained_days_ago = {"past_train_every": 10, "past_age_ceiling": 30, "older_settings": 1}
        trained_days_ago.update({f"ready_{index}": 1 for index in range(ready_insights)})
        insights = {
            name: Insight.objects.create(team=self.team, name=name, query=_trends(interval="day"))
            for name in trained_days_ago
        }
        for insight in insights.values():
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
            cache.delete(_cooldown_key(insight.id))
        config = parse_config(
            {
                **_SPLIT_PAYLOAD,
                "organization_ids": [str(self.organization.id)],
                "allow_team_ids": [self.team.id],
                "max_score_insights_per_tick": 2,
                # The team has no scored bucket, so the first-train lane would lead the train pass in its own order.
                "first_train_insights_per_tick": 0,
            }
        )
        today = NOW.replace(hour=0)
        current = interval_scoring(DEFAULT_PROFILE, IntervalType.DAY)
        older = dataclasses.replace(current, detector={**current.detector, "threshold": 0.9})
        for name, days_ago in trained_days_ago.items():
            insight = insights[name]
            scoring = older if name == "older_settings" else current
            save_state(
                self.team,
                insight.id,
                DEFAULT_PROFILE.name,
                TrainedState(
                    identity=state_identity(
                        trends_query_for(insight, DEFAULT_PROFILE), scoring, self.team, config.limits
                    ),
                    trained_at=NOW - timedelta(days=days_ago),
                    # The most overdue, so the score pass takes it first.
                    scored_through=today - timedelta(days=3 if name == "older_settings" else 2),
                    series_keys=("a",),
                    artifact_key=f"anomaly_models/{insight.id}",
                    scoring=scoring,
                ),
            )
        for kind in ScoringRun:
            cache.delete_many([_fleet_budget_key(NOW, kind), _project_budget_key(self.team.id, NOW, kind)])
        if train_budget_spent:
            cache.set(_fleet_budget_key(NOW, ScoringRun.TRAIN), config.max_queries_per_hour)

        with patch("products.signals.backend.anomaly_scores.queue.list_limited_team_attributes", return_value=[]):
            selection = select_insights(config, SelectionConfig(weighting=Weighting.UNIFORM), NOW)

        names = {
            insight.id: name.split("_")[0] if name.startswith("ready_") else name for name, insight in insights.items()
        }
        assert sorted((names[pick.insight_id], pick.run) for pick in selection.picks) == expected
        assert (
            selection.scored_stale_model,
            selection.stale_candidates,
            selection.unpicked_train_soft,
            selection.unpicked_train_hard,
        ) == stale_and_backlog


async def _run_tick(
    plan: AnomalyScoringTickPlan | Exception,
    statuses: dict[int, str],
    captured: list[AnomalyScoringTickResult] | None = None,
    waits_for: dict[int, int] | None = None,
) -> tuple[AnomalyScoringTickResult, list[int]]:
    started: list[int] = []
    starts: dict[int, asyncio.Event] = {}

    @activity.defn(name="plan_anomaly_scoring_tick_activity")
    async def fake_plan(input: AnomalyScoringTickInput) -> AnomalyScoringTickPlan:
        if isinstance(plan, Exception):
            raise plan
        return plan

    @activity.defn(name="score_anomaly_insight_activity")
    async def fake_score(input: ScoreInsightInput) -> ScoreInsightResult:
        started.append(input.pick.insight_id)
        starts.setdefault(input.pick.insight_id, asyncio.Event()).set()
        if waits_for and input.pick.insight_id in waits_for:
            # Bounded, so a pick whose other pick never starts fails the test instead of hanging it.
            await asyncio.wait_for(starts.setdefault(waits_for[input.pick.insight_id], asyncio.Event()).wait(), 10)
        return ScoreInsightResult(status=statuses.get(input.pick.insight_id, "scored"), events=1)

    @activity.defn(name="capture_anomaly_scoring_tick_activity")
    async def fake_capture(result: AnomalyScoringTickResult) -> None:
        if captured is not None:
            captured.append(result)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="anomaly-scoring-tick-test",
            workflows=[AnomalyScoringTickWorkflow],
            activities=[fake_plan, fake_score, fake_capture],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                AnomalyScoringTickWorkflow.run,
                AnomalyScoringTickInput(),
                id=f"anomaly-scoring-tick-{uuid.uuid4()}",
                task_queue="anomaly-scoring-tick-test",
            )
    return result, started


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "statuses,started,queries,stopped",
    [
        ({}, [1, 2, 3, 4, 5], 15, False),
        # The second pick of the first wave finishes, and the tick starts no new pick.
        ({1: "at_capacity"}, [1, 2], 6, True),
    ],
)
async def test_the_tick_stops_starting_picks_when_clickhouse_is_at_capacity(
    statuses: dict[int, str], started: list[int], queries: int, stopped: bool
) -> None:
    plan = AnomalyScoringTickPlan(
        enabled=True,
        picks=[InsightPick(team_id=1, insight_id=i, scored_through={}, query_cost=3) for i in range(1, 6)],
        candidates=8,
        max_concurrency=2,
        skipped_for_budget=3,
        self_driving_organization_percentage=5.0,
        ai_judge_teams=2,
        ai_judge=AIJudgeConfig(organization_percentage=1.0),
    )

    result, ran = await _run_tick(plan, statuses)

    assert sorted(ran) == started
    assert (
        result.picked,
        result.queries,
        result.skipped_for_budget,
        result.stopped_at_capacity,
        result.self_driving_organization_percentage,
        result.ai_judge_teams,
        result.ai_judge_organization_percentage,
    ) == (len(started), queries, 3, stopped, 5.0, 2, 1.0)


@pytest.mark.asyncio
async def test_shards_run_side_by_side_with_each_team_in_one_shard() -> None:
    plan = AnomalyScoringTickPlan(
        enabled=True,
        picks=[
            InsightPick(team_id=team_id, insight_id=insight_id, scored_through={})
            for team_id, insight_id in [(1, 1), (2, 3), (1, 2), (2, 4)]
        ],
        candidates=4,
        max_concurrency=1,
        shards=2,
    )

    # Pick 1 finishes only after pick 3 starts, so shards that run one after the other fail pick 1.
    result, ran = await _run_tick(plan, {}, waits_for={1: 3})

    assert sorted(ran) == [1, 2, 3, 4]
    assert (result.picked, result.errored, result.shards, result.max_shard_picks) == (4, 0, 2, 2)


@pytest.mark.asyncio
async def test_a_failed_plan_sends_a_tick_event_and_still_fails_the_workflow() -> None:
    captured: list[AnomalyScoringTickResult] = []

    with pytest.raises(WorkflowFailureError):
        await _run_tick(ClickHouseAtCapacity(), {}, captured)

    assert [(result.plan_failed, result.plan_error, result.picked) for result in captured] == [
        (True, "ClickHouseAtCapacity", 0)
    ]


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class TestAIJudgeProfile(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.team.timezone = "UTC"
        self.team.save()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self.requests: list[Any] = []

    def _run(
        self, insight: Insight, ai_judge: AIJudgeConfig, now: datetime = datetime(2026, 10, 22, 0, 30, tzinfo=UTC)
    ) -> list[dict[str, Any]]:
        data = [float(value) for value in np.random.default_rng(4).normal(100, 5, size=100)]
        for day in (-2, -8, -14):
            data[day] = 500.0
        days = [(now - timedelta(days=len(data) - 1 - day)).strftime("%Y-%m-%d") for day in range(len(data))]
        results = [{"order": 0, "label": "pageview", "days": days, "data": data, "breakdown_value": None}]
        with (
            patch("products.signals.backend.anomaly_scores.scoring.TrendsQueryRunner") as runner,
            patch("products.signals.backend.anomaly_scores.tick.emit") as emit,
            patch("products.signals.backend.anomaly_scores.tick.mark_attempted"),
            fake_judge_model(is_anomaly=False, rationale="Back to normal the next day.") as requests,
        ):
            runner.return_value.run.return_value = MagicMock(results=results)
            run_insight(
                ScoreInsightInput(
                    pick=InsightPick(team_id=self.team.id, insight_id=insight.id, scored_through={}),
                    ai_judge=ai_judge,
                ),
                now,
            )
        self.requests.extend(requests)
        return emit.call_args.args[1]

    @staticmethod
    def _members(event: dict[str, Any]) -> list[dict[str, Any]]:
        return json.loads(event["properties"]["$anomaly_details"]).get("members", [])

    def test_the_judge_is_asked_only_about_the_newest_zscore_flags_and_its_rejection_clears_the_flag(self) -> None:
        insight = Insight.objects.create(team=self.team, saved=True, name="Daily pageviews", query=_trends())

        events = self._run(insight, AIJudgeConfig(team_ids=(self.team.id,), max_checks_per_insight_per_run=2))

        zscore_flagged = [event for event in events if self._members(event)[0]["state"] == "fired"]
        judged = sorted(zscore_flagged, key=lambda event: event["properties"]["$anomaly_bucket_start"])[-2:]
        assert len(zscore_flagged) > 2 and len(self.requests) == 2
        assert {event["properties"]["$anomaly_profile"] for event in events} == {"default-v2"}
        for event in events:
            zscore, judge = self._members(event)
            assert zscore["type"] == "zscore"
            if event in judged:
                assert event["properties"]["$anomaly_flag"] == 0
                assert judge == {
                    "type": "llm",
                    "state": "not_fired",
                    "rationale": "Back to normal the next day.",
                    "kind": "none",
                    "model": LLMDetectorModel.CLAUDE_HAIKU_5_5.value,
                }
            elif event in zscore_flagged:
                assert (event["properties"]["$anomaly_flag"], judge["reason"]) == (1, "cap")
            else:
                assert (event["properties"]["$anomaly_flag"], judge["reason"]) == (0, "local_not_fired")
        assert {request.ai_product for request in self.requests} == {"signals_anomaly_scoring"}
        assert all(request.extra_headers["X-PostHog-Billable"] == "false" for request in self.requests)

    @parameterized.expand(
        [
            ("no_consent", False, 50, None, 0, "paused", timedelta(0)),
            ("daily_cap_spent_by_the_other_insight", True, 1, None, 1, "cap", timedelta(0)),
            # The second pick started before UTC midnight, and its calls come after it.
            ("daily_cap_of_the_call_day", True, 1, None, 1, "cap", timedelta(seconds=30)),
            ("daily_cap_of_the_project", True, 50, 1, 1, "cap", timedelta(0)),
        ]
    )
    def test_no_model_call_without_consent_or_past_the_daily_cap(
        self,
        _name: str,
        consent: bool,
        daily_cap: int,
        project_daily_cap: int | None,
        calls: int,
        reason: str,
        started_before_call: timedelta,
    ) -> None:
        self.organization.is_ai_data_processing_approved = consent
        self.organization.save()
        ai_judge = AIJudgeConfig(
            team_ids=(self.team.id,),
            max_checks_per_insight_per_run=10,
            max_checks_per_project_per_day=daily_cap,
            max_checks_per_project_per_day_by_team=(
                (ProjectDailyChecks(team_id=self.team.id, max_checks=project_daily_cap),)
                if project_daily_cap is not None
                else ()
            ),
        )
        first, second = (Insight.objects.create(team=self.team, saved=True, query=_trends()) for _ in range(2))

        call_time = datetime(2026, 10, 22, 0, 0, 20, tzinfo=UTC)
        with time_machine.travel(call_time, tick=False):
            self._run(first, ai_judge, call_time)
            events = self._run(second, ai_judge, call_time - started_before_call)

        assert len(self.requests) == calls
        flagged = [event for event in events if self._members(event)[0]["state"] == "fired"]
        assert flagged
        assert {(event["properties"]["$anomaly_flag"], self._members(event)[1]["reason"]) for event in flagged} == {
            (1, reason)
        }

    def test_a_bucket_returned_twice_makes_one_model_call(self) -> None:
        # Trends returns the repeated hour of a DST fall-back as two buckets with the same start.
        repeated = datetime(2026, 11, 1, 1, tzinfo=NEW_YORK)
        buckets = [repeated - timedelta(hours=hours) for hours in range(10, 0, -1)] + [repeated, repeated]
        point = ScoredPoint(bucket_start=repeated, value=90.0, score=0.99, flag=True, details={})
        scores = InsightScores(
            interval=IntervalType.HOUR,
            profile="default-v2",
            detector="ensemble",
            detector_version="v2",
            series=[ScoredSeries(series_key="s", label="pageview", breakdown_value=None, points=[point, point])],
            ai_member=LazyAndEnsemble(local={"type": "zscore"}, judge={"type": "llm"}),
            fetched=(
                FetchedSeries(
                    series_key="s",
                    label="pageview",
                    breakdown_value=None,
                    values=[10.0] * 10 + [90.0] * 2,
                    buckets=buckets,
                ),
            ),
        )
        ai_judge = AIJudgeConfig(
            team_ids=(self.team.id,), max_checks_per_insight_per_run=1, max_checks_per_project_per_day=1
        )

        with fake_judge_model(is_anomaly=True, kind="spike", rationale="A spike.") as requests:
            judged, counts = judge_flags(
                scores,
                team=self.team,
                insight=Insight(team=self.team, query=_trends(interval="hour")),
                ai_judge=ai_judge,
            )

        assert (len(requests), counts.made) == (1, 1)
        assert [point.details["members"][1]["state"] for point in judged.series[0].points] == ["fired", "fired"]
