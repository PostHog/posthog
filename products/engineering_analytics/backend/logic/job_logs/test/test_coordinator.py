from types import SimpleNamespace

from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.test import override_settings

from parameterized import parameterized

from posthog.models.team import Team

from products.engineering_analytics.backend.logic.job_logs.activity import FetchDepotJobLogInputs
from products.engineering_analytics.backend.logic.job_logs.coordinator import (
    DepotAttemptCursor,
    DepotDiscovery,
    DepotDiscoveryInputs,
    _discover_failed_depot_attempts,
    _discover_jobs_with_diagnostics,
    _github_source_params,
    _query_jobs_with_diagnostics,
)
from products.engineering_analytics.backend.logic.sources import (
    DEPOT_JOB_ATTEMPTS_SCHEMA,
    PULL_REQUESTS_SCHEMA,
    WORKFLOW_RUNS_SCHEMA,
)
from products.engineering_analytics.backend.logic.views.source_schema import (
    DEPOT_JOB_ATTEMPTS_COLUMNS,
    PULL_REQUESTS_COLUMNS,
)
from products.engineering_analytics.backend.tests._github_fixtures import (
    _pr_row,
    create_github_source,
    create_github_warehouse_table,
    create_warehouse_table_row,
    enroll_team,
    link_schema,
)
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSource
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


class TestGithubSourceParams:
    def test_extracts_integration_and_repo(self):
        job_inputs = {"auth_method": {"github_integration_id": "42"}, "repository": "PostHog/posthog"}
        assert _github_source_params(job_inputs) == (42, "PostHog/posthog")

    def test_extracts_from_flat_auth_shape(self):
        job_inputs = {"auth_method": "oauth", "github_integration_id": "42", "repository": "PostHog/posthog"}
        assert _github_source_params(job_inputs) == (42, "PostHog/posthog")

    @parameterized.expand(
        [
            ("auth_method_not_dict", {"auth_method": "oauth", "repository": "PostHog/posthog"}),
            ("missing_integration_id", {"auth_method": {}, "repository": "PostHog/posthog"}),
            ("missing_repo", {"auth_method": {"github_integration_id": "42"}}),
            (
                "unsafe_repo",
                {"auth_method": {"github_integration_id": "42"}, "repository": "PostHog/posthog/contents/x?ref=y"},
            ),
            ("none_job_inputs", None),
            ("string_job_inputs", "not a dict"),
            ("list_job_inputs", ["not", "a", "dict"]),
        ]
    )
    def test_returns_none_for_unusable_source(self, _name, job_inputs):
        assert _github_source_params(job_inputs) is None


class TestDiscoverJobsWithDiagnostics:
    @override_settings(OTLP_LOGS_INGEST_ENDPOINT="")
    def test_discovers_nothing_when_logs_endpoint_unset(self):
        assert _discover_jobs_with_diagnostics("2026-06-29T00:00:00+00:00") == []
        assert _discover_failed_depot_attempts(
            DepotDiscoveryInputs(cutoff_iso="2026-06-29T00:00:00+00:00", cursors={})
        ) == DepotDiscovery(attempts=[], cursors={})


class TestDiscoverFailedDepotAttempts(ClickhouseTestMixin, BaseTest):
    @override_settings(OTLP_LOGS_INGEST_ENDPOINT="http://localhost:8010/i/v1/logs")
    def test_discovers_recent_failed_attempts_with_decoded_ids(self) -> None:
        enroll_team(self.team)
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="src-depot",
            connection_id="src-depot",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.DEPOT,
            prefix="ci",
            job_inputs={"api_token": "depot-tok", "repository": "PostHog/posthog"},
        )

        # A pull request ref takes its head branch from the PR snapshot.
        github = create_github_source(self.team, prefix="gh", repository="PostHog/posthog")
        pull_requests = create_github_warehouse_table(
            self,
            "github_pull_requests",
            PULL_REQUESTS_COLUMNS,
            [_pr_row(77, "alice", "open", 0, "2026-09-23T10:00:00Z", head_ref="feature-x", default_branch="trunk")],
            source=github,
            prefix="gh",
        )
        link_schema(
            self.team,
            github,
            name=PULL_REQUESTS_SCHEMA,
            table=DataWarehouseTable.objects.get(team=self.team, name=pull_requests),
        )
        link_schema(
            self.team,
            github,
            name=WORKFLOW_RUNS_SCHEMA,
            table=create_warehouse_table_row(self.team, name="ghgithub_workflow_runs", source=github),
        )

        def attempt(
            attempt_id: str,
            status: str,
            finished: str,
            *,
            run_id: str = "427q556wmn",
            run_workflow_count: int = 1,
            workflow_id: str = "cccccccccc",
            ref: str | None = "refs/pull/77/merge",
            trigger: str = "pull_request",
        ) -> dict:
            return dict.fromkeys(DEPOT_JOB_ATTEMPTS_COLUMNS) | {
                "ref": ref,
                "trigger": trigger,
                "run_id": run_id,
                "run_workflow_count": run_workflow_count,
                "workflow_id": workflow_id,
                "repo": "PostHog/posthog",
                "head_sha": "abc1234",
                "workflow_name": "Backend CI on Depot",
                "job_key": "ci-backend.yml:turbo-tests:matrix-38",
                "attempt_id": attempt_id,
                "attempt": 1,
                "attempt_status": status,
                "attempt_finished_at": finished,
            }

        table_name = create_github_warehouse_table(
            self,
            "depot_job_attempts",
            DEPOT_JOB_ATTEMPTS_COLUMNS,
            [
                attempt("zf6sbbn2wh", "failed", "2026-09-24T14:55:00.000Z"),
                attempt("3v4pbsqvfc", "finished", "2026-09-24T14:59:00.000Z"),
                attempt("b82nsv77wl", "failed", "2026-09-22T14:52:30.000Z"),
                attempt(
                    "q28m5dl5rg",
                    "failed",
                    "2026-09-24T14:53:00.000Z",
                    run_id="ps_59s92fgx6c",
                    workflow_id="dddddddddd",
                    ref="refs/heads/master",
                ),
                # A run with two workflows takes the workflow's id, as the runs view keys it.
                attempt(
                    "h8qn5x801q",
                    "failed",
                    "2026-09-24T14:54:00.000Z",
                    run_id="bbbbbbbbbb",
                    run_workflow_count=2,
                    ref="refs/heads/hotfix",
                ),
                attempt(
                    "r39n6fm6sh",
                    "failed",
                    "2026-09-24T14:56:00.000Z",
                    run_id="7777777777",
                    ref=None,
                    trigger="schedule",
                ),
            ],
            source=source,
            prefix="ci",
        )
        link_schema(
            self.team,
            source,
            name=DEPOT_JOB_ATTEMPTS_SCHEMA,
            table=DataWarehouseTable.objects.get(team=self.team, name=table_name),
        )

        def fetch_inputs(
            attempt_id: str,
            run_id: int,
            job_id: int,
            branch: str,
            *,
            native_run_id: str = "427q556wmn",
            native_workflow_run_id: str = "cccccccccc",
        ) -> FetchDepotJobLogInputs:
            return FetchDepotJobLogInputs(
                team_id=self.team.pk,
                source_id=str(source.id),
                attempt_id=attempt_id,
                run_id=run_id,
                job_id=job_id,
                repo="PostHog/posthog",
                workflow_name="Backend CI on Depot",
                job_name="ci-backend.yml:turbo-tests:matrix-38",
                run_attempt=1,
                head_sha="abc1234",
                native_run_id=native_run_id,
                native_workflow_run_id=native_workflow_run_id,
                branch=branch,
            )

        push_run = fetch_inputs(
            "q28m5dl5rg",
            run_id=244340689655172,
            job_id=434527142711204,
            branch="master",
            native_run_id="ps_59s92fgx6c",
            native_workflow_run_id="dddddddddd",
        )
        two_workflow_run = fetch_inputs(
            "h8qn5x801q", run_id=223978965517241, job_id=300989664396052, branch="hotfix", native_run_id="bbbbbbbbbb"
        )
        one_workflow_run = fetch_inputs("zf6sbbn2wh", run_id=80213453736890, job_id=579485267642625, branch="feature-x")
        scheduled_run = fetch_inputs(
            "r39n6fm6sh", run_id=142532068965517, job_id=454888866849135, branch="trunk", native_run_id="7777777777"
        )
        window_start = DepotDiscoveryInputs(cutoff_iso="2026-09-24T00:00:00+00:00", cursors={})
        assert _discover_failed_depot_attempts(window_start) == DepotDiscovery(
            attempts=[push_run, two_workflow_run, one_workflow_run, scheduled_run], cursors={}
        )

        with patch("products.engineering_analytics.backend.logic.job_logs.coordinator.MAX_DISCOVERED_JOBS", 3):
            first_tick = _discover_failed_depot_attempts(window_start)
            second_tick = _discover_failed_depot_attempts(
                DepotDiscoveryInputs(cutoff_iso=window_start.cutoff_iso, cursors=first_tick.cursors)
            )
        cursor = DepotAttemptCursor(finished_at="2026-09-24T14:55:00.000Z", attempt_id="zf6sbbn2wh")
        assert first_tick == DepotDiscovery(
            attempts=[push_run, two_workflow_run, one_workflow_run], cursors={str(source.id): cursor}
        )
        assert second_tick == DepotDiscovery(attempts=[scheduled_run], cursors={})


class TestQueryJobsWithDiagnostics:
    @patch("products.engineering_analytics.backend.logic.job_logs.coordinator.execute_hogql_query")
    def test_bypasses_warehouse_access_control(self, mock_execute):
        mock_execute.return_value = SimpleNamespace(columns=["job_id"], results=[])
        _query_jobs_with_diagnostics(Team(pk=1), "devex_", "2026-06-30T00:00:00+00:00", "PostHog/posthog")
        mock_execute.assert_called_once()
        assert mock_execute.call_args.kwargs["bypass_warehouse_access_control"] is True
