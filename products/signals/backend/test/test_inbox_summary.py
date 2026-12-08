from datetime import UTC, datetime, timedelta
from io import StringIO
from uuid import UUID

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from celery.exceptions import Retry
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration, Integration
from posthog.models.user_integration import UserIntegration

from products.access_control.backend.models.access_control import AccessControl
from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.artefact_schemas import PullRequestLink
from products.signals.backend.facade.api import get_inbox_summary
from products.signals.backend.inbox_summary import sync_pull_request_participants
from products.signals.backend.models import (
    SignalReport,
    SignalReportArtefact,
    SignalReportCheck,
    SignalReportMonitoringAttempt,
    SignalReportPullRequest,
    SignalReportTask,
)
from products.signals.backend.pull_requests import schedule_participant_refresh, update_pull_request_state
from products.signals.backend.tasks import refresh_pull_request_participants, refresh_pull_request_review_decision
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.models import Channel, Task, TaskRun

NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)
MERGED_AT = NOW - timedelta(days=1)


@time_machine.travel(NOW, tick=False)
class TestInboxSummary(APIBaseTest):
    def make_pr(
        self,
        number: int = 1,
        *,
        team: Team | None = None,
        merged_at: datetime | None = MERGED_AT,
        participant_ids: list[int] | None = None,
        participant_logins: list[str] | None = None,
        verified: bool = True,
        relationship: str = "implementation",
        state: str = "merged",
        pk: UUID | None = None,
    ) -> SignalReportPullRequest:
        team = team or self.team
        if participant_ids is not None and participant_logins is None:
            participant_logins = [f"user-{participant_id}" for participant_id in participant_ids]
        pr = SignalReportPullRequest.objects.for_team(team.id).create(
            pk=pk,
            team=team,
            repository="example/app",
            number=number,
            url=f"https://github.com/example/app/pull/{number}",
            state=state,
            merged_at=merged_at,
            participant_ids=participant_ids,
            participant_logins=participant_logins,
            participants_synced_at=NOW if participant_ids is not None else None,
        )
        report = SignalReport.objects.create(team=team, title="Example report", summary="Example finding")
        task = Task.objects.create(team=team, title="Example task", description="", origin_product="signals")
        SignalReportTask.objects.create(team=team, report=report, task=task, relationship=relationship)
        run = TaskRun.objects.create(team=team, task=task, status=TaskRun.Status.COMPLETED)
        TaskRun.objects.filter(id=run.id).update(
            output={"pr_url": pr.url}, state={"verified_pr_urls": [pr.url] if verified else []}
        )
        return pr

    def summary(self, query: str = "") -> dict:
        response = self.client.get(f"/api/projects/{self.team.id}/signals/inbox_summary/{query}")
        assert response.status_code == 200, response.data
        return response.json()

    def test_counts_verified_implementation_prs_and_distinct_people(self) -> None:
        self.make_pr(1, participant_ids=[10, 20])
        self.make_pr(2, participant_ids=[20, 30])
        self.make_pr(3, participant_ids=[40], verified=False)
        self.make_pr(4, participant_ids=[50], relationship="research")
        self.make_pr(5, participant_ids=[60], relationship="discussion")
        self.make_pr(6, participant_ids=[70], state="open")
        foreign_team = Team.objects.create(organization=self.organization)
        self.make_pr(7, team=foreign_team, participant_ids=[80])
        with patch("products.signals.backend.inbox_summary.GitHubIntegration.first_for_team_repository") as github:
            result = self.summary("?scope=for-you&reviewer=123")
        github.assert_not_called()
        assert result == {
            "period_start": "2026-09-13T12:00:00Z",
            "period_end": "2026-09-20T12:00:00Z",
            "merged_pr_count": 2,
            "people_count": 3,
            "participation_complete": True,
            "pull_requests": [
                {"repository": "example/app", "number": 1, "url": "https://github.com/example/app/pull/1"},
                {"repository": "example/app", "number": 2, "url": "https://github.com/example/app/pull/2"},
            ],
            "people": [
                {"id": 10, "login": "user-10"},
                {"id": 20, "login": "user-20"},
                {"id": 30, "login": "user-30"},
            ],
        }

    def test_a_pr_with_multiple_task_associations_counts_once(self) -> None:
        self.make_pr(participant_ids=[10])
        gate = SignalReportTask.objects.get(team=self.team)
        report = SignalReport.objects.create(team=self.team, title="Second report", summary="Example")
        SignalReportTask.objects.create(
            team=self.team, report=report, task_id=gate.task_id, relationship="implementation"
        )
        assert self.summary()["merged_pr_count"] == 1

    def test_attribution_uses_repository_and_number_not_the_first_attached_url(self) -> None:
        pr = self.make_pr(1, participant_ids=[10])
        SignalReportPullRequest.objects.for_team(self.team.id).filter(id=pr.id).update(
            url="https://github.com/EXAMPLE/APP/pull/1/files"
        )
        TaskRun.objects.filter(team=self.team).update(
            state={"verified_pr_urls": ["https://github.com/Example/App/pull/1"]}
        )
        self.make_pr(10, verified=False, participant_ids=[20])
        assert self.summary()["merged_pr_count"] == 0
        tasks_facade.normalize_verified_pull_request_urls_batch(team_id=self.team.id)
        assert self.summary()["merged_pr_count"] == 1

    def test_window_is_half_open_and_uses_merge_time(self) -> None:
        included = self.make_pr(1, merged_at=NOW - timedelta(days=7), participant_ids=[])
        excluded = [
            self.make_pr(2, merged_at=NOW - timedelta(days=7, microseconds=1), participant_ids=[]),
            self.make_pr(3, merged_at=NOW, participant_ids=[]),
            self.make_pr(4, merged_at=None, participant_ids=[]),
        ]
        with CaptureQueriesContext(connection) as queries:
            assert self.summary()["merged_pr_count"] == 1
        pull_request_queries = [
            query["sql"] for query in queries if 'FROM "signals_signalreportpullrequest"' in query["sql"]
        ]
        assert len(pull_request_queries) == 2
        candidate_query, provenance_query = pull_request_queries
        assert '"signals_signalreportpullrequest"."merged_at" >= ' in candidate_query
        assert '"posthog_task_run"' not in candidate_query
        assert included.id.hex in provenance_query
        assert all(pr.id.hex not in provenance_query for pr in excluded)

    def test_missing_participation_is_unknown_not_a_partial_count(self) -> None:
        self.make_pr(1, participant_ids=[10])
        self.make_pr(2)
        result = self.summary()
        assert result["merged_pr_count"] == 2
        assert result["people_count"] is None
        assert result["participation_complete"] is False

    def test_no_merges_returns_zero(self) -> None:
        result = self.summary()
        assert result["merged_pr_count"] == 0
        assert result["people_count"] == 0
        assert result["participation_complete"] is True
        assert result["pull_requests"] == []
        assert result["people"] == []

    def test_another_project_is_not_accessible(self) -> None:
        other_team = Team.objects.create(organization=Organization.objects.create(name="Other organization"))
        self.make_pr(team=other_team, participant_ids=[10])
        assert self.client.get(f"/api/projects/{other_team.id}/signals/inbox_summary/").status_code in (403, 404)

    def test_access_to_one_task_does_not_grant_access_to_project_totals(self) -> None:
        self.make_pr(participant_ids=[10])
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "restricted@example.com", "test-password")
        membership = OrganizationMembership.objects.get(user=member, organization=self.organization)
        AccessControl.objects.create(
            team=self.team, resource="task", access_level="none", organization_member=membership
        )
        AccessControl.objects.create(
            team=self.team,
            resource="task",
            resource_id=str(Task.objects.get(team=self.team).id),
            access_level="editor",
            organization_member=membership,
        )
        self.client.force_login(member)
        assert self.client.get(f"/api/projects/{self.team.id}/signals/inbox_summary/").status_code == 403

    def test_explicitly_denied_tasks_do_not_contribute_to_summary(self) -> None:
        self.make_pr(1, participant_ids=[10])
        denied_task_id = SignalReportTask.objects.get(team=self.team).task_id
        self.make_pr(2, participant_ids=[20])
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "restricted@example.com", "test-password")
        membership = OrganizationMembership.objects.get(user=member, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="task",
            resource_id=str(denied_task_id),
            access_level="none",
            organization_member=membership,
        )
        self.client.force_login(member)

        result = self.summary()

        assert result["merged_pr_count"] == 1
        assert result["pull_requests"] == [
            {"repository": "example/app", "number": 2, "url": "https://github.com/example/app/pull/2"}
        ]

    @parameterized.expand([("member", 1), ("none", 0)])
    def test_creator_exemption_requires_project_access(self, project_level: str, expected_count: int) -> None:
        self.make_pr(participant_ids=[10])
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        creator = User.objects.create_and_join(self.organization, "task-creator@example.com", None)
        Task.objects.filter(team=self.team).update(created_by=creator)
        AccessControl.objects.create(team=self.team, resource="task", access_level="none")
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.pk), access_level=project_level
        )

        summary = get_inbox_summary(team_id=self.team.pk, user=creator)

        assert summary.merged_pr_count == expected_count

    def test_tasks_in_another_users_personal_channel_do_not_contribute_to_summary(self) -> None:
        self.make_pr(participant_ids=[10])
        personal = Channel.objects.create(
            team=self.team,
            name="me",
            channel_type=Channel.ChannelType.PERSONAL,
            created_by=self.user,
        )
        Task.objects.filter(team=self.team).update(channel=personal)
        member = User.objects.create_and_join(self.organization, "channel-member@example.com", "test-password")
        self.client.force_login(member)

        result = self.summary()

        assert result["merged_pr_count"] == 0
        assert result["pull_requests"] == []

    def test_authentication_is_required(self) -> None:
        self.client.logout()
        assert self.client.get(f"/api/projects/{self.team.id}/signals/inbox_summary/").status_code in (401, 403)

    def github(self) -> MagicMock:
        github = MagicMock()
        github.installation_can_access_repository.return_value = True
        github.get_pull_request.return_value = {
            "success": True,
            "merged": True,
            "merged_at": MERGED_AT.isoformat(),
            "merged_by": {"id": 10, "type": "User", "login": "example-merger"},
        }
        github.get_pull_request_reviews.return_value = []
        return github

    def sync(self, github: MagicMock) -> None:
        with patch(
            "products.signals.backend.inbox_summary.GitHubIntegration.first_for_team_repository", return_value=github
        ):
            sync_pull_request_participants(team_id=self.team.id, repository="example/app", pr_number=1)

    def test_sync_keeps_human_approvals_before_merge_and_deduplicates(self) -> None:
        pr = self.make_pr(merged_at=None)
        github = self.github()
        github.get_pull_request_reviews.return_value = [
            {
                "state": state,
                "submitted_at": submitted_at.isoformat(),
                "user": {"id": user_id, "type": user_type, "login": login},
            }
            for state, submitted_at, user_id, user_type, login in [
                ("APPROVED", NOW - timedelta(days=10), 20, "User", "example-approver"),
                ("APPROVED", MERGED_AT, 10, "User", "example-merger"),
                ("APPROVED", MERGED_AT, 20, "User", "renamed-approver"),
                ("DISMISSED", MERGED_AT, 30, "User", "dismissed-approver"),
                ("CHANGES_REQUESTED", MERGED_AT, 40, "User", "example-reviewer"),
                ("APPROVED", NOW, 50, "User", "late-approver"),
                ("APPROVED", MERGED_AT, 60, "Bot", "example-app"),
                ("APPROVED", MERGED_AT, 70, "User", "example[bot]"),
            ]
        ]
        self.sync(github)
        self.sync(github)
        pr.refresh_from_db()
        assert pr.merged_at == MERGED_AT
        assert pr.participant_ids == [10, 20]
        assert pr.participant_logins == ["example-merger", "renamed-approver"]
        assert pr.participants_synced_at == NOW

    def test_sync_uses_the_attributed_tasks_personal_github_integration(self) -> None:
        pr = self.make_pr(merged_at=None)
        personal = UserIntegration.objects.create(user=self.user, kind="github", integration_id="123")
        task = Task.objects.get(team=self.team)
        task.created_by = self.user
        task.github_user_integration = personal
        task.save(update_fields=["created_by", "github_user_integration", "updated_at"])
        github = self.github()
        with (
            patch(
                "products.signals.backend.inbox_summary.UserGitHubIntegration", return_value=github
            ) as personal_github,
            patch("products.signals.backend.inbox_summary.GitHubIntegration.first_for_team_repository") as team_github,
        ):
            sync_pull_request_participants(team_id=self.team.id, repository="example/app", pr_number=1)
        personal_github.assert_called_once_with(personal, source="signals_inbox_summary", priority=Priority.BATCH)
        github.installation_can_access_repository.assert_called_once_with("example/app", raise_on_transient=True)
        team_github.assert_not_called()
        pr.refresh_from_db()
        assert pr.participant_ids == [10]
        assert pr.participant_logins == ["example-merger"]

    def test_sync_falls_back_when_the_attributed_integration_lost_repository_access(self) -> None:
        pr = self.make_pr(merged_at=None)
        integration = Integration.objects.create(team=self.team, kind="github", integration_id="123")
        task = Task.objects.get(team=self.team)
        task.github_integration = integration
        task.save(update_fields=["github_integration", "updated_at"])
        fallback = self.github()
        with (
            patch.object(GitHubIntegration, "installation_can_access_repository", return_value=False) as access,
            patch.object(GitHubIntegration, "first_for_team_repository", return_value=fallback) as find_fallback,
        ):
            sync_pull_request_participants(team_id=self.team.id, repository="example/app", pr_number=1)
        access.assert_called_once_with("example/app", raise_on_transient=True)
        find_fallback.assert_called_once_with(
            self.team.id, "example/app", source="signals_inbox_summary", priority=Priority.BATCH
        )
        pr.refresh_from_db()
        assert pr.participant_ids == [10]

    def test_sync_tries_a_team_reader_after_a_personal_reader_exhausts_its_budget(self) -> None:
        pr = self.make_pr(merged_at=None)
        personal = UserIntegration.objects.create(user=self.user, kind="github", integration_id="123")
        task = Task.objects.get(team=self.team)
        task.created_by = self.user
        task.github_user_integration = personal
        task.save(update_fields=["created_by", "github_user_integration", "updated_at"])
        attributed = self.github()
        attributed.installation_can_access_repository.side_effect = GitHubEgressBudgetExhausted("shed")
        fallback = self.github()
        with (
            patch("products.signals.backend.inbox_summary.UserGitHubIntegration", return_value=attributed),
            patch.object(GitHubIntegration, "first_for_team_repository", return_value=fallback),
        ):
            sync_pull_request_participants(team_id=self.team.id, repository="example/app", pr_number=1)
        pr.refresh_from_db()
        assert pr.participant_ids == [10]

    def test_sync_retries_when_repository_access_probes_fail_transiently(self) -> None:
        self.make_pr(merged_at=None)
        integration = Integration.objects.create(team=self.team, kind="github", integration_id="123")
        task = Task.objects.get(team=self.team)
        task.github_integration = integration
        task.save(update_fields=["github_integration", "updated_at"])
        error = GitHubIntegrationError("GitHub unavailable", status_code=503)
        with (
            patch.object(GitHubIntegration, "installation_can_access_repository", side_effect=error),
            patch.object(GitHubIntegration, "first_for_team_repository", return_value=None),
            self.assertRaises(GitHubIntegrationError),
        ):
            sync_pull_request_participants(team_id=self.team.id, repository="example/app", pr_number=1)

    def test_refresh_uses_githubs_retry_delay(self) -> None:
        error = GitHubRateLimitError("rate limited", retry_after=120)
        with (
            patch("products.signals.backend.tasks.sync_pull_request_participants", side_effect=error),
            patch.object(refresh_pull_request_participants, "retry", side_effect=Retry()) as retry,
            self.assertRaises(Retry),
        ):
            refresh_pull_request_participants._orig_run(team_id=self.team.id, repository="example/app", pr_number=1)
        retry.assert_called_once_with(exc=error, countdown=120)

    def test_participant_refreshes_for_the_same_pr_are_coalesced(self) -> None:
        pr = self.make_pr()
        with patch("products.signals.backend.tasks.refresh_pull_request_participants.delay") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                schedule_participant_refresh(pr)
                schedule_participant_refresh(pr)
        enqueue.assert_called_once_with(team_id=self.team.id, repository="example/app", pr_number=1)

    def test_participant_enqueue_failure_does_not_stop_the_review_refresh(self) -> None:
        pr = self.make_pr()
        github = MagicMock()
        github.get_pull_request_snapshot.return_value = {"success": True, "review_decision": "approved"}
        with (
            patch(
                "products.signals.backend.tasks.refresh_pull_request_participants.delay",
                side_effect=RuntimeError("broker unavailable"),
            ) as enqueue,
            patch("products.signals.backend.pull_requests.cache.delete", side_effect=RuntimeError("cache unavailable")),
            patch("products.signals.backend.tasks.GitHubIntegration.first_for_team_repository", return_value=github),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                refresh_pull_request_review_decision.run(team_id=self.team.id, repository="example/app", pr_number=1)
        enqueue.assert_called_once_with(team_id=self.team.id, repository="example/app", pr_number=1)
        pr.refresh_from_db()
        assert pr.review_decision == SignalReportPullRequest.ReviewDecision.APPROVED

    @parameterized.expand(
        [
            ("stale_draft_becomes_open", "draft", None, "open", "open"),
            ("stale_open_becomes_draft", "open", None, "draft", "draft"),
            ("merged_is_kept", "merged", MERGED_AT, "open", "merged"),
            ("missing_state_is_ignored", "draft", None, None, "draft"),
        ]
    )
    def test_review_refresh_repairs_stale_state(
        self, _name: str, stored: str, merged_at: datetime | None, fresh: str | None, expected: str
    ) -> None:
        pr = self.make_pr(state=stored, merged_at=merged_at)
        github = MagicMock()
        github.get_pull_request_snapshot.return_value = {"success": True, "state": fresh, "review_decision": None}
        with patch("products.signals.backend.tasks.GitHubIntegration.first_for_team_repository", return_value=github):
            refresh_pull_request_review_decision.run(team_id=self.team.id, repository="example/app", pr_number=1)
        pr.refresh_from_db()
        assert pr.state == expected

    def test_cache_failure_does_not_stop_participant_or_review_refresh(self) -> None:
        pr = self.make_pr()
        github = MagicMock()
        github.get_pull_request_snapshot.return_value = {"success": True, "review_decision": "approved"}
        with (
            patch("products.signals.backend.pull_requests.cache.add", side_effect=RuntimeError("cache unavailable")),
            patch("products.signals.backend.tasks.refresh_pull_request_participants.delay") as enqueue,
            patch("products.signals.backend.tasks.GitHubIntegration.first_for_team_repository", return_value=github),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                refresh_pull_request_review_decision.run(team_id=self.team.id, repository="example/app", pr_number=1)
        enqueue.assert_called_once_with(team_id=self.team.id, repository="example/app", pr_number=1)
        pr.refresh_from_db()
        assert pr.review_decision == SignalReportPullRequest.ReviewDecision.APPROVED

    @parameterized.expand([("missing_merger",), ("missing_review_page",), ("invalid_approval_time",)])
    def test_incomplete_github_data_does_not_store_partial_people(self, failure: str) -> None:
        pr = self.make_pr(merged_at=None)
        github = self.github()
        if failure == "missing_merger":
            github.get_pull_request.return_value["merged_by"] = None
        elif failure == "missing_review_page":
            github.get_pull_request_reviews.side_effect = GitHubIntegrationError("Missing page")
        else:
            github.get_pull_request_reviews.return_value = [{"state": "APPROVED", "submitted_at": "invalid"}]
        with self.assertRaises(GitHubIntegrationError):
            self.sync(github)
        pr.refresh_from_db()
        assert pr.merged_at == MERGED_AT
        assert pr.participant_ids is None
        assert pr.participant_logins is None
        assert pr.participants_synced_at is None

    @parameterized.expand([("recent", 1, False), ("old", 30, False), ("reviews_unavailable", 1, True)])
    @patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=True)
    def test_merge_time_repair_retries_report_completion_after_commit(
        self, _name: str, days_ago: int, reviews_fail: bool, _flag: MagicMock
    ) -> None:
        pr = self.make_pr(merged_at=None)
        report = SignalReportTask.objects.get(team=self.team).report
        report.status = SignalReport.Status.READY
        report.save(update_fields=["status"])
        link = SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(report.id),
            content=PullRequestLink(url=pr.url),
            attribution=ArtefactAttribution.system(),
        )
        link.pull_request = pr
        link.save(update_fields=["pull_request"])
        check = SignalReportCheck.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            report=report,
            title="Verify the implementation",
            kind=SignalReportCheck.Kind.AGENT,
            config={},
            soak_minutes=60,
            next_run_at=NOW,
            expires_at=NOW + timedelta(days=30),
        )
        merged_at = NOW - timedelta(days=days_ago)
        github = self.github()
        github.get_pull_request.return_value["merged_at"] = merged_at.isoformat()
        if reviews_fail:
            github.get_pull_request_reviews.side_effect = GitHubIntegrationError("Reviews unavailable")
        with self.captureOnCommitCallbacks(execute=True):
            if reviews_fail:
                with self.assertRaises(GitHubIntegrationError):
                    self.sync(github)
            else:
                self.sync(github)
            report.refresh_from_db()
            assert report.status == SignalReport.Status.READY
        if days_ago > 7:
            github.get_pull_request_reviews.assert_not_called()
        pr.refresh_from_db()
        completed_report = SignalReport.objects.get(team_id=self.team.id, id=report.id)
        assert pr.merged_at == merged_at
        assert completed_report.status == SignalReport.Status.MONITORING
        assert completed_report.monitoring_started_at == merged_at
        attempt = SignalReportMonitoringAttempt.objects.for_team(self.team.id).get(report=completed_report)
        assert attempt.monitoring_started_at == merged_at
        assert list(attempt.check_versions) == [str(check.id)]

    def test_a_failed_refresh_keeps_the_last_complete_snapshot(self) -> None:
        pr = self.make_pr(participant_ids=[10, 20])
        github = self.github()
        github.get_pull_request_reviews.side_effect = GitHubIntegrationError("Reviews not available")
        with self.assertRaises(GitHubIntegrationError):
            self.sync(github)
        pr.refresh_from_db()
        assert pr.participant_ids == [10, 20]
        assert pr.participant_logins == ["user-10", "user-20"]
        assert pr.participants_synced_at == NOW

    def test_sync_finds_the_pr_by_identity_before_checking_provenance(self) -> None:
        pr = self.make_pr(merged_at=None)
        other = self.make_pr(2, merged_at=None)
        with CaptureQueriesContext(connection) as queries:
            self.sync(self.github())
        pull_request_reads = [
            query["sql"]
            for query in queries
            if query["sql"].startswith("SELECT") and 'FROM "signals_signalreportpullrequest"' in query["sql"]
        ]
        identity_query, provenance_query = pull_request_reads[:2]
        assert '"posthog_task_run"' not in identity_query
        assert pr.id.hex in provenance_query
        assert other.id.hex not in provenance_query
        pr.refresh_from_db()
        assert pr.participants_synced_at == NOW

    @parameterized.expand([("manual", False, "implementation"), ("research", True, "research")])
    def test_sync_skips_unattributed_prs(self, _name: str, verified: bool, relationship: str) -> None:
        self.make_pr(verified=verified, relationship=relationship)
        github = self.github()
        self.sync(github)
        github.get_pull_request.assert_not_called()

    def test_merge_schedules_refresh_after_commit(self) -> None:
        self.make_pr(state="open", merged_at=None)
        with patch("products.signals.backend.tasks.refresh_pull_request_participants.delay") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                update_pull_request_state(
                    team_id=self.team.id, repository="example/app", number=1, state="merged", merged_at=MERGED_AT
                )
                enqueue.assert_not_called()
            enqueue.assert_called_once_with(team_id=self.team.id, repository="example/app", pr_number=1)

    def test_backfill_is_bounded_resumable_and_includes_missing_merge_times(self) -> None:
        # The frozen clock gives UUIDT IDs no reliable order, so the IDs are explicit.
        # The unverified PR sorts first to check that a page with no verified PRs still advances the cursor.
        unverified = self.make_pr(5, verified=False, pk=UUID(int=1))
        self.make_pr(1, merged_at=None, pk=UUID(int=2))
        self.make_pr(2, pk=UUID(int=3))
        self.make_pr(3, merged_at=NOW - timedelta(days=30), pk=UUID(int=4))
        existing = self.make_pr(4, participant_ids=[10], pk=UUID(int=5))
        SignalReportPullRequest.objects.for_team(self.team.id).filter(id=existing.id).update(participant_logins=None)
        with patch("products.signals.backend.tasks.refresh_pull_request_participants.delay") as enqueue:
            output = StringIO()
            call_command(
                "backfill_inbox_summary",
                team_id=self.team.id,
                after=unverified.id,
                limit=1,
                dry_run=True,
                stdout=output,
            )
            enqueue.assert_not_called()
            assert "Would queue 1 pull requests" in output.getvalue()
            output = StringIO()
            call_command("backfill_inbox_summary", team_id=self.team.id, limit=1, stdout=output)
            enqueue.assert_not_called()
            assert f"Resume with --after {unverified.id}" in output.getvalue()
            output = StringIO()
            call_command("backfill_inbox_summary", team_id=self.team.id, after=unverified.id, limit=1, stdout=output)
            assert enqueue.call_count == 1
            cursor = output.getvalue().split("--after ")[1].strip()
            call_command("backfill_inbox_summary", team_id=self.team.id, after=cursor, stdout=StringIO())
            assert sorted(call.kwargs["pr_number"] for call in enqueue.call_args_list) == [1, 2, 4]


class TestPullRequestReviewPagination(SimpleTestCase):
    @parameterized.expand([("../example/app", 1), ("example/app?path=other", 1), ("example/app", 0)])
    def test_rejects_invalid_identity_before_network_access(self, repository: str, number: int) -> None:
        github = GitHubIntegration(MagicMock(kind="github"), source="test", priority=Priority.CRITICAL)
        with patch.object(github, "_installation_authenticated_get_pages") as fetch:
            with self.assertRaises(GitHubIntegrationError):
                github.get_pull_request_reviews(repository, number)
            fetch.assert_not_called()

    def test_reads_every_page(self) -> None:
        github = GitHubIntegration(MagicMock(kind="github"), source="test", priority=Priority.CRITICAL)
        first = MagicMock(
            status_code=200, links={"next": {"url": "https://api.github.com/repos/example/app/pulls/1/reviews?page=2"}}
        )
        first.json.return_value = [{"id": index} for index in range(100)]
        second = MagicMock(status_code=200, links={})
        second.json.return_value = [{"id": 100}]
        with patch.object(github, "_installation_authenticated_get", side_effect=[first, second]):
            assert len(github.get_pull_request_reviews("example/app", 1)) == 101

    def test_rejects_partial_pages(self) -> None:
        github = GitHubIntegration(MagicMock(kind="github"), source="test", priority=Priority.CRITICAL)
        with patch.object(github, "_installation_authenticated_get_pages", return_value=([MagicMock()], False)):
            with self.assertRaises(GitHubIntegrationError):
                github.get_pull_request_reviews("example/app", 1)
