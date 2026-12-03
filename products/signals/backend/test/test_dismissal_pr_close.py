import uuid

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from celery.exceptions import Retry
from parameterized import parameterized

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.models.team.team import Team
from posthog.models.user import User

from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.artefact_schemas import Dismissal
from products.signals.backend.implementation_pr import (
    PrCloseReason,
    close_implementation_pr_for_report,
    fetch_implementation_pr_state_for_reports,
)
from products.signals.backend.models import (
    SignalActorKind,
    SignalReport,
    SignalReportArtefact,
    SignalReportAssignment,
    SignalReportTask,
)
from products.signals.backend.pull_requests import link_pull_request
from products.signals.backend.recurrence import fixed_dismissal_at
from products.signals.backend.report_assignments import (
    PullRequestDetails,
    create_claim,
    update_assignments_for_pull_request,
)
from products.signals.backend.tasks import close_dismissed_report_pr, close_inactive_report_pr
from products.tasks.backend.models import Task, TaskRun

_PR_URL = "https://github.com/PostHog/posthog/pull/123"


class TestClosePrWhenReportDismissed(BaseTest):
    """The post_save receiver is the single choke point that closes a report's PR on archive."""

    def _create_report(self, report_status=SignalReport.Status.READY) -> SignalReport:
        return SignalReport.objects.create(
            team=self.team,
            status=report_status,
            title="Test report",
            summary="Test summary",
            signal_count=1,
            total_weight=1.0,
        )

    def _save_transition(self, report: SignalReport, new_status: SignalReport.Status, **kwargs) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            updated = report.transition_to(new_status, **kwargs)
            report.save(update_fields=updated)

    @parameterized.expand(
        [
            ("suppressed", SignalReport.Status.READY, SignalReport.Status.SUPPRESSED, {}, "suppressed", False),
            (
                "snooze_from_ready",
                SignalReport.Status.READY,
                SignalReport.Status.POTENTIAL,
                {"snooze_for": 5},
                "snoozed",
                False,
            ),
            ("snooze_from_resolved", SignalReport.Status.RESOLVED, SignalReport.Status.POTENTIAL, {}, "snoozed", False),
            # A caller that named itself must reach the task, or the comment on the PR can only
            # say the report was dismissed, never by whom.
            (
                "suppressed_by_a_caller",
                SignalReport.Status.READY,
                SignalReport.Status.SUPPRESSED,
                {},
                "suppressed",
                True,
            ),
        ]
    )
    def test_archive_transition_enqueues_close_task(
        self, _name, source_status, new_status, transition_kwargs, expected_reason, with_actor
    ):
        report = self._create_report(report_status=source_status)
        if with_actor:
            report._transition_actor = ArtefactAttribution.from_user(self.user.id)  # type: ignore[attr-defined]
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            self._save_transition(report, new_status, **transition_kwargs)
        mock_task.delay.assert_called_once_with(
            report_id=str(report.id),
            team_id=self.team.id,
            reason=expected_reason,
            actor_user_id=self.user.id if with_actor else None,
        )

    def test_full_save_on_dismiss_enqueues_close_task(self):
        report = self._create_report()
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                report.transition_to(SignalReport.Status.SUPPRESSED)
                report.save()
        mock_task.delay.assert_called_once_with(
            report_id=str(report.id),
            team_id=self.team.id,
            reason="suppressed",
            actor_user_id=None,
        )

    def test_full_save_without_status_change_does_not_enqueue(self):
        report = self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                report.title = "edited"
                report.save()
        mock_task.delay.assert_not_called()

    def test_born_suppressed_report_does_not_enqueue(self):
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        mock_task.delay.assert_not_called()

    def test_restore_from_suppressed_does_not_enqueue(self):
        report = self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            self._save_transition(report, SignalReport.Status.POTENTIAL)
        mock_task.delay.assert_not_called()

    def test_pipeline_reset_to_potential_does_not_enqueue(self):
        report = self._create_report(report_status=SignalReport.Status.IN_PROGRESS)
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            self._save_transition(report, SignalReport.Status.POTENTIAL, error="not actionable")
        mock_task.delay.assert_not_called()

    def test_resolve_outside_the_state_api_does_not_enqueue(self):
        # The PR-merge webhook resolves through transition_to directly. Its PR is merged, so the
        # receiver must not try to close it.
        report = self._create_report()
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            self._save_transition(report, SignalReport.Status.RESOLVED)
        mock_task.delay.assert_not_called()

    def test_pr_merge_enqueues_completed_tracker_close(self):
        report = self._create_report()
        SignalReportAssignment.all_teams.create(
            team=self.team,
            report=report,
            pr_url=_PR_URL,
            repository="posthog/posthog",
            pr_number=123,
            pr_state=SignalReportAssignment.PrState.OPEN,
        )

        with patch("products.signals.backend.tasks.close_report_tracker_issue") as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                update_assignments_for_pull_request(
                    team_ids=[self.team.id],
                    repository="posthog/posthog",
                    pr_number=123,
                    pr_state=SignalReportAssignment.PrState.MERGED,
                )

        mock_task.delay.assert_called_once_with(
            report_id=str(report.id), team_id=self.team.id, completed=True, actor_user_id=None
        )

    def test_deleting_a_report_enqueues_a_tracker_close(self):
        # A deleted report never returns to the inbox, so its tracker issue would otherwise stay
        # open with nothing left to answer it.
        report = self._create_report()

        with patch("products.signals.backend.tasks.close_report_tracker_issue") as mock_task:
            self._save_transition(report, SignalReport.Status.DELETED)

        mock_task.delay.assert_called_once_with(
            report_id=str(report.id), team_id=self.team.id, completed=False, actor_user_id=None
        )

    def test_pr_closed_webhook_does_not_enqueue_for_any_linked_report(self):
        reports = [self._create_report(), self._create_report()]
        for report in reports:
            SignalReportArtefact.append_dismissal(
                team_id=self.team.id,
                report_id=str(report.id),
                content=Dismissal(reason="already_fixed"),
                attribution=ArtefactAttribution.system(),
            )
            SignalReportAssignment.all_teams.create(
                team=self.team,
                report=report,
                pr_url=_PR_URL,
                repository="posthog/posthog",
                pr_number=123,
                pr_state=SignalReportAssignment.PrState.OPEN,
            )

        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                update_assignments_for_pull_request(
                    team_ids=[self.team.id],
                    repository="posthog/posthog",
                    pr_number=123,
                    pr_state=SignalReportAssignment.PrState.CLOSED,
                )

        mock_task.delay.assert_not_called()
        for report in reports:
            report.refresh_from_db()
            assert report.status == SignalReport.Status.SUPPRESSED
            assert fixed_dismissal_at(report) is None
            feedback = SignalReportArtefact.latest_content(
                team_id=self.team.id, report_id=str(report.id), model=Dismissal
            )
            assert feedback is not None
            assert feedback.state == "suppressed"

    def test_unrelated_save_of_suppressed_report_does_not_enqueue(self):
        report = self._create_report(report_status=SignalReport.Status.SUPPRESSED)
        with patch("products.signals.backend.tasks.close_dismissed_report_pr") as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                report.title = "edited"
                report.save(update_fields=["title"])
        mock_task.delay.assert_not_called()


class TestCloseDismissedReportPrTask(BaseTest):
    def test_task_invokes_close_helper_with_team_report_and_reason(self):
        with patch("products.signals.backend.tasks.close_implementation_pr_for_report") as mock_close:
            close_dismissed_report_pr(report_id="report-1", team_id=self.team.id, reason="snoozed")
        mock_close.assert_called_once_with(self.team.id, "report-1", reason="snoozed", actor_user_id=None)


class TestCloseInactiveReportPrTask(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.report = SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.SUPPRESSED, title="Test report", summary="Test summary"
        )
        SignalReportAssignment.all_teams.create(
            team=self.team,
            report=self.report,
            actor_kind=SignalActorKind.SYSTEM,
            pr_url=_PR_URL,
            repository="posthog/posthog",
            pr_number=123,
            pr_state=SignalReportAssignment.PrState.OPEN,
        )
        self.github = MagicMock()
        self.github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        self.github.has_pull_request_comment.return_value = False
        self.github.comment_on_pull_request.return_value = {"success": True}
        self.github.close_pull_request.return_value = {"success": True, "number": 123, "state": "closed"}

    def _run_task(self) -> MagicMock:
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=self.github,
        ) as resolve:
            close_inactive_report_pr(report_id=str(self.report.id), team_id=self.team.id)
        return resolve

    @parameterized.expand([("first_attempt", False, 1), ("retry_after_the_comment_landed", True, 0)])
    def test_closes_the_pr_on_the_batch_lane_and_comments_once(
        self, _name: str, already_commented: bool, comments: int
    ) -> None:
        self.github.has_pull_request_comment.return_value = already_commented

        resolve = self._run_task()

        assert resolve.call_args.kwargs["priority"] == Priority.BATCH
        assert self.github.comment_on_pull_request.call_count == comments
        self.github.close_pull_request.assert_called_once_with("PostHog/posthog", 123)

    @parameterized.expand(
        [
            ("close_failed", {"return_value": {"success": False, "error": "server error"}}),
            ("rate_limited", {"side_effect": GitHubRateLimitError("rate limited", retry_after=120)}),
        ]
    )
    def test_retries_a_close_that_did_not_go_through(self, _name: str, close_outcome: dict) -> None:
        self.github.close_pull_request.configure_mock(**close_outcome)

        with patch.object(close_inactive_report_pr, "retry", side_effect=Retry()), self.assertRaises(Retry):
            self._run_task()

    def _task_pr_under_claim(self, claimant: str) -> None:
        SignalReportAssignment.all_teams.filter(report=self.report).delete()
        task = Task.objects.create(team=self.team, title="Implementation", description="Fix a bug")
        opened_by = ArtefactAttribution.from_task(str(task.id))
        claim = create_claim(
            self.report,
            ArtefactAttribution.from_user(self.user.id) if claimant == "person" else opened_by,
            task_id=str(task.id),
        )
        link_pull_request(
            report=self.report,
            details=PullRequestDetails(
                url=_PR_URL, repository="posthog/posthog", number=123, state="open", merged=False
            ),
            actor=opened_by,
            claim_id=str(claim.claim_id),
        )

    def _task_pr_under_legacy_claim(self, claimant: str) -> None:
        task = Task.objects.create(team=self.team, title="Implementation", description="Fix a bug")
        TaskRun.objects.create(team=self.team, task=task, output={"pr_url": _PR_URL})
        SignalReportTask.objects.create(team=self.team, report=self.report, task=task, relationship="implementation")
        SignalReportAssignment.all_teams.filter(report=self.report).update(
            pr_url=None,
            actor_kind=SignalActorKind.USER if claimant == "person" else SignalActorKind.TASK,
            actor_user=self.user if claimant == "person" else None,
            actor_task_id=None if claimant == "person" else task.id,
        )

    @parameterized.expand(
        [
            ("person_started_the_task", "_task_pr_under_claim", "person", False),
            ("posthog_started_the_task", "_task_pr_under_claim", "posthog", True),
            ("person_holds_a_legacy_claim", "_task_pr_under_legacy_claim", "person", False),
            ("posthog_holds_a_legacy_claim", "_task_pr_under_legacy_claim", "posthog", True),
        ]
    )
    def test_closes_only_the_task_prs_that_no_person_claimed(
        self, _name: str, setup: str, claimant: str, closes: bool
    ) -> None:
        getattr(self, setup)(claimant)

        self._run_task()

        assert self.github.close_pull_request.call_count == (1 if closes else 0)

    def test_leaves_the_pr_open_when_the_report_was_restored(self) -> None:
        SignalReport.objects.filter(pk=self.report.pk).update(status=SignalReport.Status.READY)

        self._run_task()

        self.github.close_pull_request.assert_not_called()
        self.github.comment_on_pull_request.assert_not_called()


class TestCloseImplementationPrForReport(BaseTest):
    def _link_task_pr(self, report: SignalReport, pr_url: str = _PR_URL) -> None:
        task = Task.objects.create(team=report.team, title="Implementation", description="Fix a bug")
        TaskRun.objects.create(team=report.team, task=task, output={"pr_url": pr_url})
        SignalReportTask.objects.create(team=report.team, report=report, task=task, relationship="implementation")

    def setUp(self):
        super().setUp()
        self.report = SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.READY,
            title="Test report",
            summary="Test summary",
        )
        self.assignment = SignalReportAssignment.all_teams.create(
            team=self.team,
            report=self.report,
            actor_kind=SignalActorKind.SYSTEM,
            pr_url=_PR_URL,
            repository="posthog/posthog",
            pr_number=123,
            pr_state=SignalReportAssignment.PrState.OPEN,
        )

    @parameterized.expand(
        [
            ("unclaimed", None),
            ("user", SignalActorKind.USER),
            ("agent", SignalActorKind.AGENT),
        ]
    )
    def test_does_not_touch_pr_without_trusted_claim_actor(self, _name: str, actor_kind: str | None):
        self._link_task_pr(self.report, "https://github.com/PostHog/posthog/pull/456")
        self.assignment.actor_kind = actor_kind
        self.assignment.save(update_fields=["actor_kind", "updated_at"])

        github = MagicMock()
        github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        github.close_pull_request.return_value = {"success": True}
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id)) is True
        github.get_pull_request.assert_called_once_with("PostHog/posthog", 456)
        github.close_pull_request.assert_called_once_with("PostHog/posthog", 456)

    @parameterized.expand([("current", True), ("reopened_during_comment", False)])
    def test_task_claim_actor_can_close_pr(self, _name: str, still_current: bool) -> None:
        self.assignment.actor_kind = SignalActorKind.TASK
        self.assignment.actor_task_id = uuid.uuid4()
        self.assignment.save(update_fields=["actor_kind", "actor_task_id", "updated_at"])
        github = MagicMock()
        github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        github.comment_on_pull_request.return_value = {"success": True}
        github.close_pull_request.return_value = {"success": True}
        current = True

        def comment(*args: object, **kwargs: object) -> dict[str, bool]:
            nonlocal current
            current = still_current
            return {"success": True}

        github.comment_on_pull_request.side_effect = comment

        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            assert (
                close_implementation_pr_for_report(self.team.id, str(self.report.id), before_close=lambda: current)
                is still_current
            )
        if still_current:
            github.close_pull_request.assert_called_once()
        else:
            github.close_pull_request.assert_not_called()

    @parameterized.expand(
        [
            ("suppressed", "suppressed", "assignment"),
            ("snoozed", "snoozed", "assignment"),
            ("resolved", "resolved", "assignment"),
            ("inactive", "inactive", "assignment"),
            ("legacy_suppressed", "suppressed", "legacy"),
            ("legacy_snoozed", "snoozed", "legacy"),
            ("legacy_resolved", "resolved", "legacy"),
            ("claim_without_pr", "suppressed", "claim"),
        ]
    )
    def test_comments_on_and_closes_linked_pr(self, _name: str, reason: PrCloseReason, source: str):
        if source != "assignment":
            self.assignment.delete()
            self._link_task_pr(self.report)
            if source == "claim":
                SignalReportAssignment.objects.for_team(self.team.id).create(
                    team=self.team, report=self.report, actor_kind=SignalActorKind.AGENT, actor_agent="test-agent"
                )
        github = MagicMock()
        github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        github.comment_on_pull_request.return_value = {"success": True}
        github.close_pull_request.return_value = {"success": True, "number": 123, "state": "closed"}
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ) as mock_resolve:
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id), reason=reason) is True

        mock_resolve.assert_called_once_with(
            self.team.id, "PostHog/posthog", source="signals_implementation_pr", priority=Priority.CRITICAL
        )
        comment_body = github.comment_on_pull_request.call_args.args[2]
        assert reason in comment_body
        github.close_pull_request.assert_called_once_with("PostHog/posthog", 123)
        if source == "assignment":
            self.assignment.refresh_from_db()
            pr = fetch_implementation_pr_state_for_reports([str(self.report.id)], team_id=self.team.id)[
                str(self.report.id)
            ]
            assert pr.state == "closed"
            assert pr.merged is False

    @parameterized.expand(
        [
            ("connected_github_identity", "octocat", "@octocat suppressed"),
            ("no_github_identity", None, ") was suppressed"),
            # A login reaches us from stored integration config, so a value that is not a handle
            # must not be interpolated into a comment on somebody's repository.
            ("login_that_is_not_a_handle", "not a login!", ") was suppressed"),
        ]
    )
    def test_comment_names_the_actor_and_links_the_report(self, _name: str, login: str | None, expected: str):
        github = MagicMock()
        github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        github.comment_on_pull_request.return_value = {"success": True}
        github.close_pull_request.return_value = {"success": True, "number": 123, "state": "closed"}
        with (
            patch(
                "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
                return_value=github,
            ),
            patch.object(User, "get_github_login", return_value=login),
        ):
            assert (
                close_implementation_pr_for_report(self.team.id, str(self.report.id), actor_user_id=self.user.id)
                is True
            )

        comment_body = github.comment_on_pull_request.call_args.args[2]
        assert expected in comment_body
        if login != "octocat":
            assert "@" not in comment_body
        # The report link carries the attribution GitHub cannot: it names everyone who acted.
        assert f"/project/{self.team.id}/inbox/reports/{self.report.id}?link_source=github_pr)" in comment_body

    def test_returns_false_and_skips_github_without_linked_pr(self):
        self.assignment.pr_url = None
        self.assignment.repository = None
        self.assignment.pr_number = None
        self.assignment.pr_state = None
        self.assignment.save(update_fields=["pr_url", "repository", "pr_number", "pr_state", "updated_at"])

        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository"
        ) as mock_resolve:
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id)) is False

        mock_resolve.assert_not_called()

    def test_returns_false_when_no_integration_resolves(self):
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=None,
        ):
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id)) is False

        self.assignment.refresh_from_db()
        assert self.assignment.pr_state == SignalReportAssignment.PrState.OPEN

    @parameterized.expand([("assignment",), ("legacy",)])
    def test_does_not_close_a_report_pr_from_another_team(self, source: str):
        if source == "legacy":
            self.assignment.delete()
            self._link_task_pr(self.report)
        other_team = Team.objects.create(organization=self.organization, name="Other team")

        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository"
        ) as mock_resolve:
            assert close_implementation_pr_for_report(other_team.id, str(self.report.id)) is False

        mock_resolve.assert_not_called()

        if source == "assignment":
            self.assignment.refresh_from_db()
            assert self.assignment.pr_state == SignalReportAssignment.PrState.OPEN

    def _other_report_sharing_the_pr(self, report_status: str) -> SignalReport:
        other_report = SignalReport.objects.create(
            team=self.team,
            status=report_status,
            title="Other report",
            summary="Other summary",
        )
        SignalReportAssignment.all_teams.create(
            team=self.team,
            report=other_report,
            pr_url=_PR_URL,
            repository="posthog/posthog",
            pr_number=123,
            pr_state=SignalReportAssignment.PrState.OPEN,
        )
        return other_report

    @parameterized.expand([("assignment",), ("legacy",)])
    def test_does_not_close_a_pr_another_live_report_still_uses(self, source: str):
        other_report = self._other_report_sharing_the_pr(SignalReport.Status.READY)
        if source == "legacy":
            SignalReportAssignment.objects.for_team(self.team.id).filter(report=other_report).delete()
            self._link_task_pr(other_report)

        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository"
        ) as mock_resolve:
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id)) is False

        mock_resolve.assert_not_called()
        self.assignment.refresh_from_db()
        assert self.assignment.pr_state == SignalReportAssignment.PrState.OPEN

    @parameterized.expand(
        [
            ("suppressed", SignalReport.Status.SUPPRESSED),
            ("resolved", SignalReport.Status.RESOLVED),
        ]
    )
    def test_closes_the_pr_once_every_other_linked_report_is_finished(self, _name: str, other_status: str):
        self._other_report_sharing_the_pr(other_status)
        github = MagicMock()
        github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        github.comment_on_pull_request.return_value = {"success": True}
        github.close_pull_request.return_value = {"success": True, "number": 123, "state": "closed"}

        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id)) is True

        github.close_pull_request.assert_called_once_with("PostHog/posthog", 123)

    def test_keeps_a_merge_that_lands_during_the_github_round_trip(self):
        # Closing a merged PR reports success without reopening it, so a merge that arrives after the
        # status fetch would otherwise be overwritten with closed, permanently.
        def merge_lands(*args, **kwargs):
            SignalReportAssignment.all_teams.filter(pk=self.assignment.pk).update(
                pr_state=SignalReportAssignment.PrState.MERGED,
                pr_merged=True,
            )
            return {"success": True, "number": 123, "state": "closed"}

        github = MagicMock()
        github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        github.comment_on_pull_request.return_value = {"success": True}
        github.close_pull_request.side_effect = merge_lands
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            close_implementation_pr_for_report(self.team.id, str(self.report.id))

        self.assignment.refresh_from_db()
        assert self.assignment.pr_state == SignalReportAssignment.PrState.MERGED
        assert self.assignment.pr_merged is True

    def test_does_not_write_the_result_onto_a_replacement_pr(self):
        replacement_url = "https://github.com/PostHog/posthog/pull/456"

        def reclaim_swaps_the_pr(*args, **kwargs):
            SignalReportAssignment.all_teams.filter(pk=self.assignment.pk).update(
                pr_url=replacement_url,
                pr_number=456,
                pr_state=SignalReportAssignment.PrState.OPEN,
            )
            return {"success": True, "number": 123, "state": "closed"}

        github = MagicMock()
        github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        github.comment_on_pull_request.return_value = {"success": True}
        github.close_pull_request.side_effect = reclaim_swaps_the_pr
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            close_implementation_pr_for_report(self.team.id, str(self.report.id))

        self.assignment.refresh_from_db()
        assert self.assignment.pr_url == replacement_url
        assert self.assignment.pr_state == SignalReportAssignment.PrState.OPEN

    @parameterized.expand(
        [
            (
                "already_closed",
                {"success": True, "state": "closed", "merged": False},
                SignalReportAssignment.PrState.CLOSED,
                False,
            ),
            (
                "already_merged",
                {"success": True, "state": "closed", "merged": True},
                SignalReportAssignment.PrState.MERGED,
                True,
            ),
        ]
    )
    def test_skips_comment_and_close_when_pr_not_open(
        self, _name: str, pr_status: dict, expected_state: str, expected_merged: bool
    ):
        github = MagicMock()
        github.get_pull_request.return_value = pr_status
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id)) is False

        github.comment_on_pull_request.assert_not_called()
        github.close_pull_request.assert_not_called()
        self.assignment.refresh_from_db()
        pr = fetch_implementation_pr_state_for_reports([str(self.report.id)], team_id=self.team.id)[str(self.report.id)]
        assert pr.state == expected_state
        assert pr.merged is expected_merged

    def test_skips_comment_and_close_when_status_unavailable(self):
        github = MagicMock()
        github.get_pull_request.return_value = {"success": False, "error": "boom", "status_code": 404}
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id)) is False

        github.comment_on_pull_request.assert_not_called()
        github.close_pull_request.assert_not_called()
        self.assignment.refresh_from_db()
        assert self.assignment.pr_state == SignalReportAssignment.PrState.OPEN


_REPLACEMENT_PR_URL = "https://github.com/PostHog/posthog/pull/456"


class TestSupersededPrClose(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.report = SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.READY, title="Test report", summary="Test summary"
        )
        for pr_url in (_PR_URL, _REPLACEMENT_PR_URL):
            task = Task.objects.create(
                team=self.team, title="Implementation", origin_product=Task.OriginProduct.SIGNAL_REPORT
            )
            SignalReportTask.objects.create(
                team=self.team, report=self.report, task=task, relationship="implementation"
            )
            TaskRun.objects.create(team=self.team, task=task, output={"pr_url": pr_url})

    def _github(self) -> MagicMock:
        github = MagicMock()
        github.get_pull_request.return_value = {"success": True, "state": "open", "merged": False}
        github.comment_on_pull_request.return_value = {"success": True}
        github.close_pull_request.return_value = {"success": True, "number": 123, "state": "closed"}
        return github

    def test_completion_waits_for_every_linked_pr(self) -> None:
        github = self._github()
        github.close_pull_request.side_effect = [{"success": False}, {"success": True}]
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id), require_all=True) is False
            github.close_pull_request.side_effect = None
            assert close_implementation_pr_for_report(self.team.id, str(self.report.id), require_all=True) is True

    def test_closes_the_named_pr_and_points_at_its_replacement(self):
        github = self._github()
        with patch(
            "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
            return_value=github,
        ):
            closed = close_implementation_pr_for_report(
                self.team.id,
                str(self.report.id),
                reason="superseded",
                pr_url=_PR_URL,
                replacement_pr_url=_REPLACEMENT_PR_URL,
            )

        assert closed is True
        github.close_pull_request.assert_called_once_with("PostHog/posthog", 123)
        comment_body = github.comment_on_pull_request.call_args.args[2]
        assert _REPLACEMENT_PR_URL in comment_body
        assert "superseded" not in comment_body
        # Closing the replacement is the one undo the comment must never offer: the replacement is
        # the report's newest implementation task, so closing it unmerged archives a report that is
        # still being worked.
        assert "completed the replacement" in comment_body

    def test_superseded_comment_stands_alone_without_a_replacement_url(self):
        github = self._github()
        with (
            patch(
                "products.signals.backend.implementation_pr.GitHubIntegration.first_for_team_repository",
                return_value=github,
            ),
        ):
            close_implementation_pr_for_report(self.team.id, str(self.report.id), reason="superseded", pr_url=_PR_URL)

        comment_body = github.comment_on_pull_request.call_args.args[2]
        assert "a new PR replaces this one" in comment_body
