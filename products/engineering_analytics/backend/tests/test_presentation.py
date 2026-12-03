import dataclasses
from datetime import UTC, datetime

from posthog.test.base import APIBaseTest
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

import requests
from parameterized import parameterized
from rest_framework import status

from products.data_modeling.backend.facade.models import DataWarehouseManagedViewSet
from products.engineering_analytics.backend.facade import contracts
from products.engineering_analytics.backend.logic.ci_signals_config import (
    AUTHORIZED_SOURCES_CONFIG_KEY,
    CI_SIGNAL_SOURCE_TYPES,
)
from products.engineering_analytics.backend.logic.job_logs.fetcher import FetchedJobLog
from products.engineering_analytics.backend.logic.signals.contracts import SOURCE_PRODUCT
from products.engineering_analytics.backend.presentation.views import EngineeringAnalyticsViewSet
from products.engineering_analytics.backend.tests._github_fixtures import (
    connect_github_source_without_data,
    create_github_source,
)
from products.signals.backend.models import SignalSourceConfig
from products.warehouse_sources.backend.facade.contracts import GitHubSourceCredential
from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind


class TestScopeEnrollment(SimpleTestCase):
    def test_every_action_is_enrolled_in_a_scope_list(self) -> None:
        # An extra HTTP method on an action (`@action.mapping.<verb>`) dispatches under the mapped
        # handler's name, so each mapped name needs its own scope enrollment.
        actions = {
            name
            for a in EngineeringAnalyticsViewSet.get_extra_actions()
            for name in a.mapping.values()  # type: ignore[attr-defined]
        }
        enrolled = set(EngineeringAnalyticsViewSet.scope_object_read_actions) | set(
            EngineeringAnalyticsViewSet.scope_object_write_actions
        )
        assert actions == enrolled, (
            f"unenrolled actions (personal API keys get 403): {sorted(actions - enrolled)}; "
            f"stale scope entries: {sorted(enrolled - actions)}"
        )


_VIEWS = "products.engineering_analytics.backend.facade.api"


def _pr_lifecycle() -> contracts.PRLifecycle:
    return contracts.PRLifecycle(
        pull_request=contracts.PullRequest(
            id=1010,
            number=10,
            title="PR 10",
            author=contracts.Author(handle="alice", display_name="alice", avatar_url="https://x", is_bot=False),
            repo=contracts.RepoRef(provider="github", owner="PostHog", name="posthog"),
            state=contracts.PRState.MERGED,
            is_draft=False,
            created_at=datetime(2026, 1, 10, tzinfo=UTC),
            merged_at=datetime(2026, 1, 12, tzinfo=UTC),
            closed_at=datetime(2026, 1, 12, tzinfo=UTC),
        ),
        events=[
            contracts.PRLifecycleEvent(kind=contracts.PRLifecycleEventKind.OPENED, at=datetime(2026, 1, 10, tzinfo=UTC))
        ],
    )


def _cards() -> contracts.CICardSummary:
    return contracts.CICardSummary(open_prs=5, repos=2, stuck=1, failing_ci=1)


def _current_branch_health() -> contracts.CurrentBranchHealth:
    return contracts.CurrentBranchHealth(
        default_branch="main",
        settled_workflows=101,
        failing_workflows=1,
        failing_workflow_names=["Low-volume failure"],
    )


def _pr_list_item() -> contracts.PullRequestListItem:
    return contracts.PullRequestListItem(
        number=10,
        title="PR 10",
        author=contracts.Author(handle="alice", display_name="alice", avatar_url="https://x", is_bot=False),
        repo=contracts.RepoRef(provider="github", owner="PostHog", name="posthog"),
        state=contracts.PRState.OPEN,
        is_draft=False,
        created_at=datetime(2026, 1, 10, tzinfo=UTC),
        merged_at=None,
        open_to_merge_seconds=None,
        ready_to_merge_seconds=None,
        labels=["bug"],
        ci=contracts.CIStatusRollup(runs=3, passing=2, failing=1, pending=0, inconclusive=0),
        pushes=4,
        rerun_cycles=1,
        estimated_cost_usd=None,
    )


def _workflow_health() -> contracts.WorkflowHealthItem:
    return contracts.WorkflowHealthItem(
        repo=contracts.RepoRef(provider="github", owner="PostHog", name="posthog"),
        workflow_name="CI",
        run_count=10,
        successful_run_count=9,
        conclusive_run_count=9,
        success_rate=0.9,
        p50_seconds=120.0,
        p95_seconds=600.0,
        last_failure_at=datetime(2026, 1, 20, tzinfo=UTC),
        latest_run_failed=False,
        latest_run_conclusion="success",
        latest_run_id=123,
        latest_run_attempt=1,
        granularity="day",
        buckets=[
            contracts.WorkflowHealthBucket(
                bucket_start=datetime(2026, 1, 20, tzinfo=UTC), run_count=10, completed=8, successes=7, failures=1
            )
        ],
    )


def _repo_overview() -> contracts.RepoOverview:
    return contracts.RepoOverview(
        run_count=10,
        run_count_prev=8,
        success_rate=0.9,
        success_rate_prev=0.85,
        rerun_cycles=2,
        rerun_cycles_prev=1,
        merged_pr_count=42,
        merged_pr_count_prev=40,
        reverting_pr_count=2,
        reverting_pr_count_prev=1,
        revert_share=2 / 42,
        revert_share_prev=1 / 40,
        median_open_to_merge_seconds=3600.0,
        median_open_to_merge_seconds_prev=4000.0,
        median_ready_to_merge_seconds=3000.0,
        median_ready_to_merge_seconds_prev=3500.0,
        billable_minutes=100.0,
        billable_minutes_prev=90.0,
        estimated_cost_usd=12.5,
        estimated_cost_usd_prev=11.0,
        cost_per_merge_usd=0.3,
        cost_per_merge_usd_prev=0.275,
        merge_queue_billable_minutes=30.0,
        merge_queue_billable_minutes_prev=0.0,
        depot_ci_billable_minutes=20.0,
        depot_ci_billable_minutes_prev=0.0,
        merge_queue_merged_pr_count=38,
        merge_queue_merged_pr_count_prev=35,
        merge_queue_median_first_gate_to_merge_seconds=1920.0,
        merge_queue_median_first_gate_to_merge_seconds_prev=2460.0,
        merge_queue_p90_first_gate_to_merge_seconds=11280.0,
        merge_queue_p90_first_gate_to_merge_seconds_prev=13500.0,
        merge_queue_p95_first_gate_to_merge_seconds=15600.0,
        merge_queue_p95_first_gate_to_merge_seconds_prev=17700.0,
        merge_queue_p99_first_gate_to_merge_seconds=22200.0,
        merge_queue_p99_first_gate_to_merge_seconds_prev=25200.0,
        merge_queue_avg_attempts_per_merge=2.0,
        merge_queue_avg_attempts_per_merge_prev=1.8,
        merge_queue_multi_attempt_merge_share=0.42,
        merge_queue_multi_attempt_merge_share_prev=0.38,
        merge_queue_failed_gate_merge_share=0.34,
        merge_queue_failed_gate_merge_share_prev=0.28,
        merge_queue_trunk_available=True,
        merge_queue_failed_or_cancelled_share=0.044,
        merge_queue_failed_or_cancelled_share_prev=0.032,
        merge_queue_skip_the_line_count=8,
        merge_queue_skip_the_line_count_prev=5,
        median_time_to_green_seconds=780.0,
        median_time_to_green_seconds_prev=540.0,
        jobs_available=True,
        default_branch="master",
        cost_series=[],
        cost_series_granularity="day",
        time_to_green_series=[],
        time_to_green_series_granularity="day",
        success_rate_series=[],
        success_rate_series_granularity="day",
        open_to_merge_series=[],
        open_to_merge_series_granularity="day",
        ready_to_merge_series=[],
        ready_to_merge_series_granularity="day",
        revert_share_series=[],
        revert_share_series_granularity="day",
        delivery_pipeline=contracts.DeliveryPipeline(
            merged_pr_count=38,
            stages=[
                contracts.DeliveryStageTiming(
                    stage=contracts.DeliveryStage.OPEN_TO_GATE,
                    median_seconds=58800.0,
                    p90_seconds=180000.0,
                    pr_count=36,
                ),
                contracts.DeliveryStageTiming(
                    stage=contracts.DeliveryStage.GATE_TO_MERGE, median_seconds=1920.0, p90_seconds=11280.0, pr_count=36
                ),
            ],
        ),
    )


def _workflow_run() -> contracts.WorkflowRunDetail:
    return contracts.WorkflowRunDetail(
        repo=contracts.RepoRef(provider="github", owner="PostHog", name="posthog"),
        id=7777,
        workflow_name="CI",
        head_sha="abc123def456",
        head_branch="master",
        status="completed",
        conclusion="failure",
        run_started_at=datetime(2026, 1, 20, tzinfo=UTC),
        updated_at=datetime(2026, 1, 20, tzinfo=UTC),
        duration_seconds=120,
        run_attempt=2,
        pr_number=42,
        commit_pr_number=None,
        is_merge_queue=False,
    )


def _workflow_job() -> contracts.WorkflowJob:
    return contracts.WorkflowJob(
        id=91000,
        run_id=9100,
        name="build",
        status="completed",
        conclusion="success",
        started_at=datetime(2026, 1, 20, tzinfo=UTC),
        completed_at=datetime(2026, 1, 20, tzinfo=UTC),
        duration_seconds=120,
        runner_provider="self_hosted",
        runner_label="16-core",
        estimated_cost_usd=0.05,
    )


_LOG_INSIGHTS = "products.engineering_analytics.backend.logic.job_log_insights"
_PAT = GitHubSourceCredential(personal_access_token="invented-token")
_TIMING_PARAMS = {"repo": "PostHog/posthog", "ci_engine": "github_actions", "run_id": "9100", "run_attempt": "1"}


class TestEngineeringAnalyticsAPI(APIBaseTest):
    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        # Source resolution runs before input validation, so the bad-input tests need a connected
        # source to reach the validation error.
        connect_github_source_without_data(cls.team, prefix="presentation")

    def _url(self, action: str) -> str:
        return f"/api/projects/{self.team.id}/engineering_analytics/{action}/"

    def test_sources_serializes(self) -> None:
        sources = [
            contracts.GitHubSource(
                id="0192f000-0000-7000-8000-000000000000", repo="PostHog/posthog", prefix="older", synced=True
            ),
            contracts.GitHubSource(
                id="0192f000-0000-7000-8000-000000000001", repo="PostHog/posthog.com", prefix="website"
            ),
        ]
        with mock.patch(f"{_VIEWS}.list_github_sources", return_value=sources):
            response = self.client.get(self._url("sources"))

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert [s["id"] for s in body] == [sources[0].id, sources[1].id]
        assert body[0] == {"id": sources[0].id, "repo": "PostHog/posthog", "prefix": "older", "synced": True}
        assert body[1]["synced"] is False

    def test_ci_signals_config_updates_the_detector_bundle(self) -> None:
        source = create_github_source(self.team)

        response = self.client.put(self._url("ci-signals-config"), {"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["enabled"] is True
        rows = SignalSourceConfig.objects.filter(team=self.team, source_product=SOURCE_PRODUCT, enabled=True)
        assert set(rows.values_list("source_type", flat=True)) == set(CI_SIGNAL_SOURCE_TYPES)
        for row in rows:
            assert str(source.id) in row.config[AUTHORIZED_SOURCES_CONFIG_KEY]

        response = self.client.put(self._url("ci-signals-config"), {"enabled": False}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["enabled"] is False
        assert not SignalSourceConfig.objects.filter(
            team=self.team,
            source_product=SOURCE_PRODUCT,
            enabled=True,
        ).exists()

    def test_author_friction_forwards_the_team_and_serializes(self) -> None:
        friction = contracts.AuthorFrictionList(
            available=True,
            window_days=30,
            ranked_author_count=12,
            github_team="team-devex",
            has_membership_data=True,
            items=[
                contracts.AuthorFriction(
                    author="alice",
                    avatar_url="",
                    score=2.5,
                    groups=[contracts.FrictionGroupShare(group=contracts.FrictionGroup.QUEUE, score=2.5)],
                    pr_count=9,
                    rank=1,
                    rank_low=1,
                    rank_high=3,
                )
            ],
        )
        with mock.patch(f"{_VIEWS}.get_author_friction", return_value=friction) as get_friction:
            response = self.client.get(self._url("author_friction"), {"github_team": "team-devex"})

        assert response.status_code == status.HTTP_200_OK
        assert get_friction.call_args.kwargs["github_team"] == "team-devex"
        assert response.json()["items"][0]["groups"] == [{"group": "queue", "score": 2.5}]

    def test_ci_cards_serializes(self) -> None:
        with mock.patch(f"{_VIEWS}.get_ci_cards", return_value=_cards()):
            response = self.client.get(self._url("ci_cards"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["open_prs"] == 5

    def test_no_github_source_returns_400(self) -> None:
        with mock.patch(f"{_VIEWS}.get_ci_cards", side_effect=contracts.GitHubSourceNotConnectedError()):
            response = self.client.get(self._url("ci_cards"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "GitHub" in response.json()["detail"]

    def test_ci_cards_forwards_source_id(self) -> None:
        source_id = "0192f000-0000-7000-8000-000000000000"
        with mock.patch(f"{_VIEWS}.get_ci_cards", return_value=_cards()) as get:
            response = self.client.get(self._url("ci_cards"), {"source_id": source_id})

        assert response.status_code == status.HTTP_200_OK
        assert get.call_args.kwargs["source_id"] == source_id

    def test_ci_cards_400_on_bad_source_id(self) -> None:
        with mock.patch(f"{_VIEWS}.get_ci_cards", side_effect=ValueError("source_id must be a UUID")):
            response = self.client.get(self._url("ci_cards"), {"source_id": "nope"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_pull_requests_serializes(self) -> None:
        result = contracts.PullRequestList(items=[_pr_list_item()], truncated=False, limit=1000)
        with mock.patch(f"{_VIEWS}.list_pull_requests", return_value=result) as listing:
            response = self.client.get(self._url("pull_requests"), {"date_from": "-7d"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["truncated"] is False
        assert body["limit"] == 1000
        assert body["items"][0]["number"] == 10
        assert body["items"][0]["ci"]["failing"] == 1
        assert body["items"][0]["pushes"] == 4
        assert body["items"][0]["rerun_cycles"] == 1
        assert body["items"][0]["estimated_cost_usd"] is None
        assert listing.call_args.kwargs["date_from"] == "-7d"

    def test_pull_requests_400_on_bad_date(self) -> None:
        with mock.patch(f"{_VIEWS}.list_pull_requests", side_effect=ValueError("bad date")):
            response = self.client.get(self._url("pull_requests"), {"date_from": "garbage"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_workflow_health_serializes(self) -> None:
        with mock.patch(f"{_VIEWS}.list_workflow_health", return_value=[_workflow_health()]):
            response = self.client.get(self._url("workflow_health"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()[0]["workflow_name"] == "CI"

    def test_workflow_health_passes_filters_through(self) -> None:
        with mock.patch(f"{_VIEWS}.list_workflow_health", return_value=[]) as list_health:
            response = self.client.get(
                self._url("workflow_health"),
                {"branch": "main", "run_scope": "pull_request"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert list_health.call_args.kwargs["branch"] == "main"
        assert list_health.call_args.kwargs["run_scope"] == "pull_request"

    @parameterized.expand(
        [
            ("default_true", {}, True),
            ("explicit_false", {"include_series": "false"}, False),
            ("explicit_true", {"include_series": "true"}, True),
        ]
    )
    def test_repo_overview_serializes_and_forwards_include_series(self, _name, params, expected) -> None:
        # The weekly digest passes this param to skip the chart queries.
        with mock.patch(f"{_VIEWS}.get_repo_overview", return_value=_repo_overview()) as get:
            response = self.client.get(self._url("repo_overview"), params)

        assert response.status_code == status.HTTP_200_OK
        assert get.call_args.kwargs["include_series"] is expected
        data = response.json()
        assert data["merged_pr_count"] == 42
        assert data["merged_pr_count_prev"] == 40
        assert data["reverting_pr_count"] == 2
        assert data["revert_share"] == 2 / 42
        # The weekly digest reads the next two keys by name.
        assert data["merge_queue_billable_minutes"] == 30.0
        assert data["depot_ci_billable_minutes"] == 20.0
        assert data["merge_queue_merged_pr_count"] == 38
        assert data["merge_queue_median_first_gate_to_merge_seconds"] == 1920.0
        assert data["merge_queue_failed_or_cancelled_share"] == 0.044
        assert data["median_time_to_green_seconds"] == 780.0
        assert data["cost_series"] == []

    def test_repo_overview_400_on_bad_include_series(self) -> None:
        with mock.patch(f"{_VIEWS}.get_repo_overview", return_value=_repo_overview()):
            response = self.client.get(self._url("repo_overview"), {"include_series": "maybe"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "include_series" in response.json()["detail"]

    def test_current_branch_health_serializes(self) -> None:
        with mock.patch(f"{_VIEWS}.get_current_branch_health", return_value=_current_branch_health()):
            response = self.client.get(self._url("current_branch_health"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "default_branch": "main",
            "settled_workflows": 101,
            "failing_workflows": 1,
            "failing_workflow_names": ["Low-volume failure"],
        }

    def test_repo_run_activity_serializes_and_forwards_branch(self) -> None:
        result = contracts.WorkflowRunActivity(
            points=[
                contracts.WorkflowRunActivityPoint(
                    run_id=9601,
                    conclusion="success",
                    run_started_at=datetime(2026, 1, 20, tzinfo=UTC),
                    duration_seconds=180,
                    head_branch="main",
                    pr_number=0,
                    head_sha="a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
                )
            ],
            truncated=False,
            limit=2000,
        )
        with mock.patch(f"{_VIEWS}.get_repo_run_activity", return_value=result) as get_activity:
            response = self.client.get(self._url("repo_run_activity"), {"branch": "main"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["points"][0]["run_id"] == 9601
        assert body["points"][0]["conclusion"] == "success"
        assert get_activity.call_args.kwargs["branch"] == "main"

    def test_pr_lifecycle_serializes(self) -> None:
        with mock.patch(f"{_VIEWS}.get_pr_lifecycle", return_value=_pr_lifecycle()) as get:
            response = self.client.get(self._url("pr_lifecycle"), {"pr_number": "10", "repo": "PostHog/posthog"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["metric_quality"] == "partial"
        assert body["pull_request"]["state"] == "merged"
        assert body["events"][0]["kind"] == "opened"
        assert get.call_args.kwargs["pr_number"] == 10
        assert get.call_args.kwargs["repo"] == "PostHog/posthog"

    @parameterized.expand(
        [
            ("pr_lifecycle", "get_pr_lifecycle", {"pr_number": "999", "repo": "PostHog/posthog"}),
            ("workflow_run", "get_workflow_run", {"run_id": "999"}),
        ]
    )
    def test_404_when_not_found(self, action: str, getter: str, params: dict[str, str]) -> None:
        with mock.patch(f"{_VIEWS}.{getter}", side_effect=contracts.NotFoundError("Not found")):
            response = self.client.get(self._url(action), params)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == {"detail": "Not found"}

    def test_resolve_branch_serializes(self) -> None:
        matches = [
            contracts.BranchPRMatch(repo="PostHog/posthog", number=42, title="Fix bug", state="merged"),
            contracts.BranchPRMatch(repo="PostHog/posthog", number=7, title=None, state=None),
        ]
        with mock.patch(f"{_VIEWS}.resolve_branch", return_value=matches) as resolve:
            response = self.client.get(self._url("resolve_branch"), {"branch": "feat/x", "repo": "PostHog/posthog"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert [(m["number"], m["repo"], m["title"], m["state"]) for m in body] == [
            (42, "PostHog/posthog", "Fix bug", "merged"),
            (7, "PostHog/posthog", None, None),
        ]
        assert resolve.call_args.kwargs["branch"] == "feat/x"
        assert resolve.call_args.kwargs["repo"] == "PostHog/posthog"

    def test_workflow_run_serializes(self) -> None:
        with mock.patch(f"{_VIEWS}.get_workflow_run", return_value=_workflow_run()) as get:
            response = self.client.get(self._url("workflow_run"), {"run_id": "7777"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["id"] == 7777
        assert body["repo"]["name"] == "posthog"
        assert body["conclusion"] == "failure"
        assert body["head_branch"] == "master"
        assert body["pr_number"] == 42
        assert get.call_args.kwargs["run_id"] == 7777

    def test_workflow_runs_serializes(self) -> None:
        with mock.patch(f"{_VIEWS}.list_workflow_runs", return_value=[_workflow_run()]) as listing:
            response = self.client.get(
                self._url("workflow_runs"), {"workflow_name": "CI", "repo": "PostHog/posthog", "branch": "main"}
            )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert len(body) == 1
        assert body[0]["id"] == 7777
        assert listing.call_args.kwargs["workflow_name"] == "CI"
        assert listing.call_args.kwargs["repo"] == "PostHog/posthog"
        assert listing.call_args.kwargs["branch"] == "main"

    def test_workflow_runner_costs_passes_branch_through(self) -> None:
        with mock.patch(f"{_VIEWS}.get_workflow_runner_costs", return_value=[]) as get_costs:
            response = self.client.get(
                self._url("workflow_runner_costs"),
                {"workflow_name": "CI", "repo": "PostHog/posthog", "branch": "main"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert get_costs.call_args.kwargs["branch"] == "main"

    def test_pr_runs_serializes(self) -> None:
        with mock.patch(f"{_VIEWS}.list_pr_runs", return_value=[_workflow_run()]) as listing:
            response = self.client.get(self._url("pr_runs"), {"pr_number": "9100", "repo": "PostHog/posthog"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert len(body) == 1 and body[0]["id"] == 7777
        assert listing.call_args.kwargs["pr_number"] == 9100
        assert listing.call_args.kwargs["repo"] == "PostHog/posthog"

    def test_pr_cost_serializes(self) -> None:
        summary = contracts.PRCostSummary(
            jobs_available=True,
            billable_minutes=2510.0,
            estimated_cost_usd=61.2,
            costed_jobs=40,
            unsettled_jobs=2,
            excluded_jobs=3,
            by_workflow=[
                contracts.WorkflowCost(
                    workflow_name="CI",
                    billable_minutes=2510.0,
                    estimated_cost_usd=61.2,
                    costed_jobs=40,
                    unsettled_jobs=2,
                    excluded_jobs=3,
                )
            ],
            by_run=[
                contracts.RunCost(run_id=9100, run_attempt=1, billable_minutes=2510.0, estimated_cost_usd=61.2),
            ],
            llm_spend=contracts.PRLLMSpend(
                cost_usd=1.5,
                input_tokens=1200,
                output_tokens=340,
                generations=4,
                cache_read_input_tokens=90000,
                cache_creation_input_tokens=8000,
                peak_context_tokens=45000,
            ),
        )
        with mock.patch(f"{_VIEWS}.get_pr_cost", return_value=summary) as getter:
            response = self.client.get(self._url("pr_cost"), {"pr_number": "10", "repo": "PostHog/posthog"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["billable_minutes"] == 2510.0 and body["unsettled_jobs"] == 2
        assert body["by_run"][0]["run_id"] == 9100 and body["by_run"][0]["estimated_cost_usd"] == 61.2
        assert body["llm_spend"] == {
            "cost_usd": 1.5,
            "input_tokens": 1200,
            "output_tokens": 340,
            "generations": 4,
            "cache_read_input_tokens": 90000,
            "cache_creation_input_tokens": 8000,
            "peak_context_tokens": 45000,
        }
        assert getter.call_args.kwargs["pr_number"] == 10
        assert getter.call_args.kwargs["repo"] == "PostHog/posthog"

    def test_workflow_jobs_serializes(self) -> None:
        with mock.patch(f"{_VIEWS}.list_workflow_jobs", return_value=[_workflow_job()]) as listing:
            response = self.client.get(self._url("workflow_jobs"), {"run_id": "9100"})

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert len(body) == 1
        assert body[0]["name"] == "build"
        assert body[0]["runner_label"] == "16-core"
        assert listing.call_args.kwargs["run_id"] == 9100

    @parameterized.expand(
        [
            ("fetch_fails", contracts.CIEngine.GITHUB_ACTIONS, _PAT, requests.ConnectionError("unreachable"), 1),
            ("log_expired", contracts.CIEngine.GITHUB_ACTIONS, _PAT, None, 1),
            ("depot_job", contracts.CIEngine.DEPOT_CI, _PAT, None, 0),
            # The team's other GitHub credentials belong to sources this reader may not be allowed to use.
            ("source_without_a_credential", contracts.CIEngine.GITHUB_ACTIONS, None, None, 0),
        ]
    )
    def test_job_log_insights_reports_log_not_read(
        self,
        _name: str,
        engine: contracts.CIEngine,
        credential: GitHubSourceCredential | None,
        fetched: Exception | None,
        fetches: int,
    ) -> None:
        job = dataclasses.replace(_workflow_job(), ci_engine=engine)
        with (
            mock.patch(f"{_LOG_INSIGHTS}.query_workflow_job", return_value=job),
            mock.patch(f"{_LOG_INSIGHTS}.warehouse_sources.github_source_credential", return_value=credential),
            mock.patch(f"{_LOG_INSIGHTS}.fetch_bounded_job_log", side_effect=[fetched]) as fetch,
            mock.patch(f"{_LOG_INSIGHTS}.GitHubIntegration.first_for_team_repository") as other_credential,
        ):
            response = self.client.get(
                self._url("job_log_insights"), {"repo": "PostHog/posthog", "run_id": "9100", "job_id": "91000"}
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "log_read": False,
            "attributed_to_steps": False,
            "job": [],
            "steps": [],
            "log_truncated": False,
        }
        assert fetch.call_count == fetches
        other_credential.assert_not_called()

    @parameterized.expand([("whole_log", False), ("part_of_the_log", True)])
    def test_job_log_insights_serves_a_completed_job_from_one_fetch(self, _name: str, truncated: bool) -> None:
        cache.clear()
        steps = [
            contracts.WorkflowJobStep(
                number=number,
                name=name,
                status="completed",
                conclusion="success",
                started_at=None,
                completed_at=None,
                duration_seconds=None,
            )
            for number, name in enumerate(["Set up job", "Restore packages", "Complete job"], start=1)
        ]
        job = dataclasses.replace(_workflow_job(), ci_engine=contracts.CIEngine.GITHUB_ACTIONS, steps=steps)
        log = FetchedJobLog(text="##[group]Run example/restore@v1\nCache hit for: packages-a1\n", truncated=truncated)
        with (
            mock.patch(f"{_LOG_INSIGHTS}.query_workflow_job", return_value=job),
            mock.patch(f"{_LOG_INSIGHTS}.warehouse_sources.github_source_credential", return_value=_PAT),
            mock.patch(f"{_LOG_INSIGHTS}.fetch_bounded_job_log", return_value=log) as fetch,
        ):
            params = {"repo": "PostHog/posthog", "run_id": "9100", "job_id": "91000"}
            first = self.client.get(self._url("job_log_insights"), params).json()
            second = self.client.get(self._url("job_log_insights"), params).json()

        hit = {"kind": "cache", "state": "hit", "count": 1, "detail": ["packages-a1"]}
        assert first == {
            "log_read": True,
            "attributed_to_steps": True,
            "job": [hit],
            "steps": [{"number": 2, "badges": [hit]}],
            "log_truncated": truncated,
        }
        assert second == first
        assert fetch.call_count == 1

    @parameterized.expand(
        [
            ("job_log_insights_job_id_missing", "job_log_insights", {"repo": "PostHog/posthog", "run_id": "9100"}),
            ("ci_data_freshness_repo_missing", "ci_data_freshness", {}),
            ("ci_timing_context_job_without_job_ids", "ci_timing_context", {**_TIMING_PARAMS, "kind": "job"}),
            (
                "ci_timing_context_job_with_two_job_ids",
                "ci_timing_context",
                {**_TIMING_PARAMS, "kind": "job", "job_ids": "1,2"},
            ),
            (
                "ci_timing_context_step_without_step_number",
                "ci_timing_context",
                {**_TIMING_PARAMS, "kind": "step", "job_ids": "1"},
            ),
            (
                "ci_timing_context_run_attempt_zero",
                "ci_timing_context",
                {**_TIMING_PARAMS, "kind": "workflow", "run_attempt": "0"},
            ),
            ("pr_lifecycle_pr_number_invalid", "pr_lifecycle", {"pr_number": "not-a-number"}),
            ("pr_lifecycle_repo_missing", "pr_lifecycle", {"pr_number": "10"}),
            ("pr_lifecycle_repo_malformed", "pr_lifecycle", {"pr_number": "10", "repo": "PostHog"}),
            ("resolve_branch_branch_missing", "resolve_branch", {}),
            ("workflow_run_run_id_invalid", "workflow_run", {"run_id": "not-a-number"}),
            ("workflow_run_engine_invalid", "workflow_run", {"run_id": "7777", "ci_engine": "unknown"}),
            ("workflow_jobs_engine_invalid", "workflow_jobs", {"run_id": "7777", "ci_engine": "unknown"}),
            ("run_failure_logs_engine_invalid", "run_failure_logs", {"run_id": "7777", "ci_engine": "unknown"}),
            ("workflow_runs_repo_missing", "workflow_runs", {"workflow_name": "CI"}),
            ("pr_runs_repo_missing", "pr_runs", {"pr_number": "10"}),
            ("pr_cost_repo_missing", "pr_cost", {"pr_number": "10"}),
            ("workflow_jobs_run_id_invalid", "workflow_jobs", {"run_id": "nope"}),
            ("author_friction_detail_author_missing", "author_friction_detail", {}),
            ("pull_request_friction_repo_missing", "pull_request_friction", {"pr_number": "10"}),
        ]
    )
    def test_bad_params_400(self, _name: str, action: str, params: dict[str, str]) -> None:
        # Each action has its own ValueError guard, so each action needs a row.
        response = self.client.get(self._url(action), params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_workflow_health_400_when_window_too_large(self) -> None:
        response = self.client.get(self._url("workflow_health"), {"date_from": "2000-01-01"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "the maximum is 366" in response.json()["detail"]

    @parameterized.expand(
        [
            ("workflow_health", {}),
            ("repo_overview", {}),
            ("repo_run_activity", {}),
            ("master_failures", {}),
            ("depot_ci_usage", {}),
            ("workflow_runs", {"workflow_name": "CI", "repo": "PostHog/posthog"}),
            ("workflow_run_activity", {"workflow_name": "CI", "repo": "PostHog/posthog"}),
            ("workflow_runner_costs", {"workflow_name": "CI", "repo": "PostHog/posthog"}),
            ("job_aggregates", {"workflow_name": "CI"}),
            ("pull_requests", {}),
            ("author_workflow_costs", {"author": "alice"}),
            ("author_llm_spend", {"author": "alice", "repo": "PostHog/posthog"}),
            ("llm_spend_coverage", {"repo": "PostHog/posthog"}),
            ("flaky_tests", {}),
            ("team_ci_health", {}),
            ("team_ci_activity", {"owner_team": "team-devex"}),
            ("team_merge_trend", {"owner_team": "team-devex"}),
            ("dora", {}),
            ("revert_outcomes", {}),
            ("delivery_summary", {"author": "alice"}),
            ("delivery_comparison", {"author": "alice"}),
            ("pull_request_timelines", {"author": "alice"}),
        ]
    )
    def test_400_names_an_unparseable_date(self, action: str, params: dict[str, str]) -> None:
        response = self.client.get(self._url(action), {**params, "date_from": "banana"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["detail"].startswith("date_from must be")

    @parameterized.expand(
        [
            ("workflow_health", {}),
            ("workflow_runs", {"workflow_name": "CI", "repo": "PostHog/posthog"}),
            ("workflow_run_activity", {"workflow_name": "CI", "repo": "PostHog/posthog"}),
            ("workflow_runner_costs", {"workflow_name": "CI", "repo": "PostHog/posthog"}),
            ("job_aggregates", {"workflow_name": "CI"}),
        ]
    )
    def test_400_on_invalid_run_scope(self, action: str, params: dict[str, str]) -> None:
        response = self.client.get(self._url(action), {**params, "run_scope": "bogus"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "run_scope must be one of" in response.json()["detail"]

    @parameterized.expand(
        [
            ("workflow_runs", "list_workflow_runs", {"workflow_name": "CI", "repo": "PostHog/posthog"}, []),
            (
                "workflow_run_activity",
                "get_workflow_run_activity",
                {"workflow_name": "CI", "repo": "PostHog/posthog"},
                contracts.WorkflowRunActivity(points=[], truncated=False, limit=2000),
            ),
            (
                "workflow_runner_costs",
                "get_workflow_runner_costs",
                {"workflow_name": "CI", "repo": "PostHog/posthog"},
                [],
            ),
            ("job_aggregates", "list_job_aggregates", {"workflow_name": "CI"}, []),
        ]
    )
    def test_forwards_run_scope(
        self, action: str, facade_function: str, params: dict[str, str], result: object
    ) -> None:
        with mock.patch(f"{_VIEWS}.{facade_function}", return_value=result) as call:
            response = self.client.get(self._url(action), {**params, "run_scope": "merge_queue"})

        assert response.status_code == status.HTTP_200_OK
        assert call.call_args.kwargs["run_scope"] == "merge_queue"

    @parameterized.expand(["sources", "quarantine"])
    def test_requires_authentication(self, action: str) -> None:
        # The permission classes sit on the shared viewset base, so one read action and one write
        # action cover every endpoint.
        self.client.logout()
        response = self.client.get(self._url(action))

        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    @parameterized.expand([("sources", "get"), ("enable", "post")])
    def test_requires_rollout_feature_flag(self, action: str, method: str) -> None:
        with mock.patch("posthoganalytics.feature_enabled", return_value=False):
            response = getattr(self.client, method)(self._url(action))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "engineering-analytics" in response.json()["detail"]

    def test_enable_is_idempotent(self) -> None:
        with mock.patch.object(DataWarehouseManagedViewSet, "sync_views") as mock_sync:
            first = self.client.post(self._url("enable"))
            second = self.client.post(self._url("enable"))

        assert first.status_code == status.HTTP_204_NO_CONTENT
        assert second.status_code == status.HTTP_204_NO_CONTENT
        # The second call must not sync again, because the post-load hook keeps the views current.
        mock_sync.assert_called_once()
        assert (
            DataWarehouseManagedViewSet.objects.filter(
                team=self.team, kind=DataWarehouseManagedViewSetKind.ENGINEERING_ANALYTICS
            ).count()
            == 1
        )
