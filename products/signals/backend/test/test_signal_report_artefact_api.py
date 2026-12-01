import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, patch

from django.core.management import call_command
from django.utils import timezone

from asgiref.sync import async_to_sync, sync_to_async
from parameterized import parameterized
from rest_framework import status
from social_django.models import UserSocialAuth

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import GitHubInstallationUnavailableError, Integration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.temporal.oauth import SIGNALS_APP_CLIENT_ID_DEV

from products.signals.backend.artefact_schemas import (
    DISMISSAL_NOTE_MAX_LENGTH,
    CodeReference,
    NoteArtefact,
    Priority,
    PriorityAssessment,
    ReportLink,
    ReviewerCorrections,
    SuggestedReviewerEntry,
    TaskRunArtefact,
)
from products.signals.backend.enums import ReportLinkKind
from products.signals.backend.implementation_pr import ImplementationPr
from products.signals.backend.models import (
    ArtefactAttribution,
    SignalActorKind,
    SignalReport,
    SignalReportArtefact,
    SignalReportAssignment,
    SignalReportPullRequest,
    SignalReportSuggestedReviewer,
    SignalTeamConfig,
    SignalUserAutonomyConfig,
)
from products.signals.backend.reviewer_correction_notes import ForwardedCorrectionNotes
from products.signals.backend.scout_harness.profile.builders import _recent_reviewer_corrections
from products.signals.backend.scout_harness.tools.notes import list_notes
from products.signals.backend.scout_report.persistence import add_scout_report_reviewers

# Task ORM model needed to build cross-product fixtures; the tasks facade exposes DTOs only.
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.repo_selection_types import RepoSelectionResult
from products.tasks.backend.models import Channel, Task, TaskRun

REVIEWER_TELEMETRY_MODULE = "products.signals.backend.report_generation.reviewer_telemetry"


def _attach_github_login(user: User, login: str, *, uid: str | None = None) -> None:
    UserSocialAuth.objects.create(
        user=user,
        provider="github",
        uid=uid or f"gh-{login}",
        extra_data={"login": login},
    )


class TestSignalReportArtefactViewSet(APIBaseTest):
    @parameterized.expand([("impact_measurement_plan",), ("reviewer_corrections",), ("check_authoring",)])
    def test_system_decision_type_cannot_be_written(self, artefact_type: str) -> None:
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            {"artefact_type": artefact_type, "content": {}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "read-only" in response.json()["error"]

    def _list_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/"

    def _assignment(self, report: SignalReport) -> dict:
        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert response.status_code == status.HTTP_200_OK
        return response.json()["reviewer_assignment"]

    def _detail_url(self, report_id: str, artefact_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/{artefact_id}/"

    def _create_report(self, team: Team | None = None) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=SignalReport.Status.READY,
            title="Test report",
            summary="Test summary",
            signal_count=1,
            total_weight=1.0,
        )

    def _create_artefact(
        self,
        report: SignalReport,
        *,
        artefact_type: str = SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
        content: list | dict | None = None,
    ) -> SignalReportArtefact:
        if content is None:
            content = []
        return SignalReportArtefact.objects.create(
            team=report.team,
            report=report,
            type=artefact_type,
            content=json.dumps(content),
        )

    def _create_org_member(self, email: str, *, github_login: str | None = None) -> User:
        user = User.objects.create(email=email)
        OrganizationMembership.objects.create(user=user, organization=self.organization)
        if github_login is not None:
            _attach_github_login(user, github_login, uid=f"gh-{email}")
        return user

    def _reviewer_filter_matches(self, report: SignalReport, reviewer: User) -> bool:
        response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/?suggested_reviewers={reviewer.uuid}")
        assert response.status_code == status.HTTP_200_OK
        return str(report.id) in {row["id"] for row in response.json()["results"]}

    def _latest_reviewers(self, report: SignalReport) -> list:
        # suggested_reviewers is append-only: the current reviewers are the latest row's content.
        artefact = (
            SignalReportArtefact.objects.filter(
                report=report, type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS
            )
            .order_by("-created_at")
            .first()
        )
        return json.loads(artefact.content) if artefact else []

    def _reviewers_count(self, report: SignalReport) -> int:
        return SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS
        ).count()

    @parameterized.expand([False, True])
    def test_detail_tolerates_legacy_reviewer_data(self, enabled: bool) -> None:
        report = self._create_report()
        row = self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid), "relevant_commits": None}])
        with patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=enabled):
            assert not self._assignment(report)["needs_review"]
            commit = {"sha": "abcdef0", "url": "https://example.com/commit", "reason": "Fix"}
            row.content = json.dumps(
                [
                    {
                        "user_uuid": str(self.user.uuid),
                        "relevant_commits": [commit, {}, "invalid"],
                        "source_skill": {},
                    },
                    {},
                ]
            )
            row.save(update_fields=["content"])
            assignment = self._assignment(report)
            assert assignment["needs_review"]
            response = self.client.put(
                f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/",
                {
                    "action": "replace",
                    "content": [{"user_uuid": str(self.user.uuid)}],
                    "expected_reviewers": assignment["state"],
                },
                format="json",
            )
            assert response.status_code == 200, response.json()
            reviewers = self._latest_reviewers(report)
            assert len(reviewers) == 1
            assert reviewers[0]["user_uuid"] == str(self.user.uuid)
            assert reviewers[0]["relevant_commits"] == [commit]
            assert reviewers[0]["source_skill"] is None
            repaired = self._assignment(report)
            assert repaired["needs_review"]
            assert not repaired["confirmed"]
            assert self._reviewers_count(report) == 2
            original = row.content
            row.refresh_from_db()
            assert row.content == original

    @parameterized.expand([True, False])
    def test_explicit_targets_preserve_people_missing_from_an_old_client_list(self, enabled: bool) -> None:
        report = self._create_report()
        other = self._create_org_member("other-reviewer@example.com")
        self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid)}, {"user_uuid": str(other.uuid)}])
        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/"
        with patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=enabled):
            response = self.client.put(
                url, {"action": "remove", "targets": [{"user_uuid": str(self.user.uuid)}], "content": []}, format="json"
            )
        assert response.status_code == 200, response.json()
        assert [entry["user_uuid"] for entry in self._latest_reviewers(report)] == [str(other.uuid)]
        assert "reviewer_assignment" not in response.json()
        assert self._assignment(report)["confirmed"] is False

    @patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=True)
    def test_confirm_requires_the_displayed_state_and_does_not_repeat_membership(self, _flag) -> None:
        report = self._create_report()
        self._create_artefact(report, content=[])
        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/"
        state = self._assignment(report)["state"]
        added = self.client.put(url, {"action": "add", "content": [{"user_uuid": str(self.user.uuid)}]}, format="json")
        assert added.status_code == 200, added.json()
        stale = self.client.put(url, {"action": "confirm", "content": [], "expected_reviewers": state}, format="json")
        assert stale.status_code == 409
        state = self._assignment(report)["state"]
        confirmed = self.client.put(
            url, {"action": "confirm", "content": [], "expected_reviewers": state}, format="json"
        )
        assert confirmed.status_code == 200, confirmed.json()
        assert self._assignment(report)["confirmed"] is True
        assert "reviewer_assignment" not in self.client.get(self._list_url(str(report.id))).json()
        assert confirmed.json()["id"] == added.json()["id"]
        assert self._reviewers_count(report) == 2

    @patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=True)
    def test_full_replacement_without_state_cannot_erase_new_members(self, _flag) -> None:
        report = self._create_report()
        self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid)}])
        response = self.client.put(
            f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/", {"content": []}, format="json"
        )
        assert response.status_code == 409
        assert self._reviewers_count(report) == 1

    @patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=True)
    def test_failed_selection_from_user_attributed_api_preserves_recipients(self, _flag) -> None:
        report = self._create_report()
        previous = self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid)}])
        authorization = {"mode": "user", "user_id": self.user.id}
        previous.implementation_authorization = authorization
        previous.save(update_fields=["implementation_authorization"])
        state = self._assignment(report)["state"]
        response = self.client.post(
            self._list_url(str(report.id)),
            {
                "artefact_type": "suggested_reviewers",
                "content": [],
                "expected_reviewers": state,
                "reviewer_outcome": "lookup_failed",
                "reviewer_retry_reason": "Lookup unavailable",
            },
            format="json",
        )
        assert response.status_code == 201, response.json()
        assert [entry["user_uuid"] for entry in self._latest_reviewers(report)] == [str(self.user.uuid)]
        assert self._reviewers_count(report) == 1
        previous.refresh_from_db()
        assert previous.implementation_authorization == authorization

    # --- GET list ---

    def test_list_returns_results_envelope(self):
        report = self._create_report()
        self._create_artefact(report, content=[{"github_login": "alice"}])
        self._create_artefact(
            report,
            artefact_type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT,
            content={"priority": "P1"},
        )

        response = self.client.get(self._list_url(str(report.id)))
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 2
        assert len(data["results"]) == 2
        types = {row["type"] for row in data["results"]}
        assert types == {"suggested_reviewers", "priority_judgment"}

    @parameterized.expand(
        [
            ("one_type", "note", False, ["note"]),
            ("several_types", "signal_finding, note", False, ["note", "signal_finding"]),
            ("blank_returns_every_readable_type", "", False, ["note", "priority_judgment", "signal_finding"]),
            ("staff_selects_a_scoring_type", "ranking_score", True, ["ranking_score"]),
        ]
    )
    def test_list_filters_by_type(self, _name: str, type_filter: str, is_staff: bool, expected: list[str]) -> None:
        self.user.is_staff = is_staff
        self.user.save()
        report = self._create_report()
        for artefact_type in ("signal_finding", "note", "priority_judgment", "ranking_score"):
            self._create_artefact(report, artefact_type=artefact_type, content={})

        response = self.client.get(self._list_url(str(report.id)), {"type": type_filter})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert sorted(row["type"] for row in response.json()["results"]) == expected
        assert response.json()["count"] == len(expected)

    @parameterized.expand(
        [
            ("unknown_type", "evidence", True, True, "evidence", frozenset()),
            (
                "scoring_type_for_non_staff",
                "ranking_score",
                False,
                True,
                "ranking_score",
                SignalReportArtefact.SYSTEM_SCORING_ARTEFACT_TYPES | SignalReportArtefact.INTERNAL_ARTEFACT_TYPES,
            ),
            (
                "internal_type_beside_a_readable_one",
                "note,check_authoring",
                False,
                True,
                "check_authoring",
                SignalReportArtefact.SYSTEM_SCORING_ARTEFACT_TYPES | SignalReportArtefact.INTERNAL_ARTEFACT_TYPES,
            ),
            (
                "observation_with_monitoring_off",
                "check_observation",
                True,
                False,
                "check_observation",
                frozenset({"check_observation"}),
            ),
        ]
    )
    def test_list_type_filter_rejects_types_the_caller_cannot_read(
        self,
        _name: str,
        type_filter: str,
        is_staff: bool,
        monitoring: bool,
        invalid: str,
        hidden: frozenset[str],
    ) -> None:
        self.user.is_staff = is_staff
        self.user.save()
        report = self._create_report()

        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=monitoring):
            response = self.client.get(self._list_url(str(report.id)), {"type": type_filter})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "type"
        accepted = sorted(set(SignalReportArtefact.ArtefactType.values) - hidden)
        assert response.json()["detail"] == (
            f"Invalid artefact type(s): {invalid}. Accepted values: {', '.join(accepted)}."
        )

    @parameterized.expand([("enabled", True), ("disabled", False)])
    def test_monitoring_observation_reads_and_counts_follow_the_flag(self, _name: str, enabled: bool) -> None:
        report = self._create_report()
        observation = self._create_artefact(
            report,
            artefact_type="check_observation",
            content={"check_id": str(uuid.uuid4()), "explanation": "Interim measurement."},
        )
        with patch("products.signals.backend.report_content_gates.feature_enabled_or_false", return_value=enabled):
            response = self.client.get(self._list_url(str(report.id)))
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["count"] == int(enabled)
            assert self.client.get(self._detail_url(str(report.id), str(observation.id))).status_code == (
                status.HTTP_200_OK if enabled else status.HTTP_404_NOT_FOUND
            )
            report_url = f"/api/projects/{self.team.id}/signals/reports/"
            assert self.client.get(f"{report_url}{report.id}/").json()["artefact_count"] == int(enabled)
            assert self.client.get(report_url).json()["results"][0]["artefact_count"] == int(enabled)

    def test_list_enriches_suggested_reviewers_with_user(self):
        member = self._create_org_member("alice@example.com", github_login="Alice")
        report = self._create_report()
        self._create_artefact(report, content=[{"github_login": "alice", "github_name": "Alice"}])

        response = self.client.get(self._list_url(str(report.id)))
        assert response.status_code == status.HTTP_200_OK
        rows = response.json()["results"]
        reviewer = rows[0]["content"][0]
        assert reviewer["github_login"] == "alice"
        assert reviewer["user"] is not None
        assert reviewer["user"]["uuid"] == str(member.uuid)
        assert reviewer["user"]["email"] == "alice@example.com"

    def test_list_unknown_login_returns_null_user(self):
        report = self._create_report()
        self._create_artefact(report, content=[{"github_login": "nobody"}])

        response = self.client.get(self._list_url(str(report.id)))
        assert response.status_code == status.HTTP_200_OK
        rows = response.json()["results"]
        assert rows[0]["content"][0]["user"] is None

    def test_list_scoped_to_report_and_team(self):
        report = self._create_report()
        other_report = self._create_report()
        self._create_artefact(report, content=[{"github_login": "alice"}])
        self._create_artefact(other_report, content=[{"github_login": "bob"}])

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_team_report = self._create_report(team=other_team)
        self._create_artefact(other_team_report, content=[{"github_login": "carol"}])

        response = self.client.get(self._list_url(str(report.id)))
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["content"][0]["github_login"] == "alice"

    @parameterized.expand([("sig_praise",), ("bulk_download",), ("not-a-uuid",)])
    def test_list_non_uuid_report_id_returns_404_not_500(self, report_id):
        # Agents whose prompt only carries a signal_id pass it as report_id; it can never be a
        # report UUID, so this must 404 rather than 500 from the ORM coercing it to a UUID.
        response = self.client.get(self._list_url(report_id))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    # --- GET retrieve ---

    def test_retrieve_returns_single_enriched_artefact(self):
        member = self._create_org_member("bob@example.com", github_login="bob")
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "bob"}])

        response = self.client.get(self._detail_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["id"] == str(artefact.id)
        assert body["content"][0]["user"]["uuid"] == str(member.uuid)

    def test_retrieve_artefact_from_other_team_returns_404(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_report = self._create_report(team=other_team)
        artefact = self._create_artefact(other_report, content=[{"github_login": "alice"}])

        response = self.client.get(self._detail_url(str(other_report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    # --- PUT (update) ---

    def test_put_sets_full_list(self):
        report = self._create_report()
        artefact = self._create_artefact(
            report,
            content=[{"github_login": "alice", "github_name": "Alice", "relevant_commits": []}],
        )

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "Bob"}, {"github_login": "Carol"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        stored = self._latest_reviewers(report)
        assert [r["github_login"] for r in stored] == ["bob", "carol"]
        assert all(r["relevant_commits"] == [] for r in stored)

    def test_put_keeps_legacy_reviewer_with_oversized_reasons(self):
        report = self._create_report()
        artefact = self._create_artefact(
            report,
            content=[
                {
                    "github_login": "alice",
                    "reason": "x" * 501,
                    "relevant_commits": [
                        {"sha": "abc123f", "url": "https://example.com/c/abc123f", "reason": "y" * 501}
                    ],
                }
            ],
        )

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice"}]}),
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        reviewer = self._latest_reviewers(report)[0]
        assert reviewer["reason"] is None
        assert reviewer["relevant_commits"] == [
            {"sha": "abc123f", "url": "https://example.com/c/abc123f", "reason": ""}
        ]

    def test_put_appends_new_status_row_keeping_history(self):
        report = self._create_report()
        original = self._create_artefact(
            report,
            content=[{"github_login": "alice", "github_name": "Alice", "relevant_commits": []}],
        )

        response = self.client.put(
            self._detail_url(str(report.id), str(original.id)),
            data=json.dumps({"content": [{"github_login": "bob"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK

        # A new status row is appended; the original is preserved untouched (the log keeps history).
        assert self._reviewers_count(report) == 2
        original.refresh_from_db()
        assert [r["github_login"] for r in json.loads(original.content)] == ["alice"]

        new_id = response.json()["id"]
        assert new_id != str(original.id)
        new_row = SignalReportArtefact.objects.get(id=new_id)
        assert [r["github_login"] for r in json.loads(new_row.content)] == ["bob"]
        assert [r["github_login"] for r in self._latest_reviewers(report)] == ["bob"]

    @parameterized.expand(
        [
            ("put_session", "put", None, True),
            ("put_inbox_and_task_key", "put", ["inbox:write", "task:write"], True),
            ("put_inbox_only_key", "put", ["inbox:write"], False),
            ("post_inbox_and_task_key", "post", ["inbox:write", "task:write"], True),
            ("post_inbox_only_key", "post", ["inbox:write"], False),
        ]
    )
    def test_reviewer_writes_need_task_scope_and_re_evaluate_autostart(
        self, _name: str, method: str, scopes: list[str] | None, allowed: bool
    ):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}])
        if scopes is not None:
            api_key = self.create_personal_api_key_with_scopes(scopes)
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")
        content = [{"github_login": "alice"}, {"github_login": "bob"}]

        with patch(
            "products.signals.backend.auto_start.maybe_autostart_from_report_artefacts",
            new_callable=AsyncMock,
        ) as mock_autostart:
            with self.captureOnCommitCallbacks(execute=True):
                if method == "put":
                    response = self.client.put(
                        self._detail_url(str(report.id), str(artefact.id)),
                        data=json.dumps({"content": content}),
                        content_type="application/json",
                    )
                else:
                    response = self.client.post(
                        self._list_url(str(report.id)),
                        data=json.dumps({"artefact_type": "suggested_reviewers", "content": content}),
                        content_type="application/json",
                    )

        if allowed:
            assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.content
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert [r["github_login"] for r in self._latest_reviewers(report)] == (
            ["alice", "bob"] if allowed else ["alice"]
        )
        assert mock_autostart.await_count == (1 if allowed else 0)
        if allowed:
            assert mock_autostart.call_args.kwargs["report_id"] == str(report.id)
            assert mock_autostart.call_args.kwargs["team_id"] == self.team.id
            assert mock_autostart.call_args.kwargs["triggering_user_id"] == self.user.id

    def test_put_adding_reviewer_notifies_added_reviewer_on_commit(self):
        # Manually adding a reviewer enqueues a Slack ping (after commit) for only the newly-added
        # login, attributed so the actor is excluded — the point of this feature.
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}])

        with (
            patch("products.signals.backend.views.send_reviewer_added_slack_notifications") as mock_task,
            patch(
                "products.signals.backend.auto_start.maybe_autostart_from_report_artefacts",
                new_callable=AsyncMock,
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.put(
                    self._detail_url(str(report.id), str(artefact.id)),
                    data=json.dumps({"content": [{"github_login": "alice"}, {"github_login": "bob"}]}),
                    content_type="application/json",
                )

        assert response.status_code == status.HTTP_200_OK
        mock_task.delay.assert_called_once()
        kwargs = mock_task.delay.call_args.kwargs
        assert kwargs["added_github_logins"] == ["bob"]
        assert kwargs["team_id"] == self.team.id
        assert kwargs["exclude_user_id"] == self.user.id

    @parameterized.expand(
        [
            ("open_pr", SignalReportAssignment.PrState.OPEN, True),
            ("merged_pr", SignalReportAssignment.PrState.MERGED, False),
            ("no_pr", None, False),
        ]
    )
    def test_put_adding_reviewer_queues_github_assignment_for_a_reviewable_pr(
        self, _name: str, pr_state: str | None, expected: bool
    ):
        # A reviewer added after the PR opened still reaches GitHub's "Assigned to me", which is
        # the wiring this feature depends on. A closed PR and a report with no PR queue nothing.
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}])
        if pr_state is not None:
            SignalReportAssignment.objects.create(
                team_id=self.team.id,
                report_id=report.id,
                pr_url="https://github.com/PostHog/posthog/pull/7",
                repository="posthog/posthog",
                pr_number=7,
                pr_state=pr_state,
                pr_merged=pr_state == SignalReportAssignment.PrState.MERGED,
            )

        with (
            patch("products.signals.backend.tasks.assign_reviewers_on_implementation_pr.delay") as mock_delay,
            patch("products.signals.backend.views.send_reviewer_added_slack_notifications"),
            patch(
                "products.signals.backend.auto_start.maybe_autostart_from_report_artefacts",
                new_callable=AsyncMock,
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.put(
                    self._detail_url(str(report.id), str(artefact.id)),
                    data=json.dumps({"content": [{"github_login": "alice"}, {"github_login": "bob"}]}),
                    content_type="application/json",
                )

        assert response.status_code == status.HTTP_200_OK
        assert mock_delay.called is expected

    def test_put_removing_reviewer_does_not_notify(self):
        # Removing a reviewer is not an add, so nobody is pinged.
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}, {"github_login": "bob"}])

        with (
            patch("products.signals.backend.views.send_reviewer_added_slack_notifications") as mock_task,
            patch(
                "products.signals.backend.auto_start.maybe_autostart_from_report_artefacts",
                new_callable=AsyncMock,
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.put(
                    self._detail_url(str(report.id), str(artefact.id)),
                    data=json.dumps({"content": [{"github_login": "alice"}]}),
                    content_type="application/json",
                )

        assert response.status_code == status.HTTP_200_OK
        mock_task.delay.assert_not_called()

    @parameterized.expand([("impersonated", True), ("genuine", False)])
    def test_put_reviewer_change_forwards_scout_note_only_for_genuine_edit(self, _name, impersonated):
        # A reviewer edit steers scouts only when it is a genuine team edit. A support-staff edit made
        # while impersonating is not team ownership evidence, so it forwards no scout note — matching
        # the reviewer-corrections profile, which already excludes impersonated rows. The activity row
        # and the edit itself still stand either way.
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}, {"github_login": "bob"}])

        with (
            patch("products.signals.backend.views.is_impersonated_session", return_value=impersonated),
            patch(
                "products.signals.backend.views.forward_reviewer_correction_note",
                return_value=ForwardedCorrectionNotes(note_ids=(), targets_resolved=0),
            ) as mock_forward,
            patch(
                "products.signals.backend.auto_start.maybe_autostart_from_report_artefacts",
                new_callable=AsyncMock,
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.put(
                    self._detail_url(str(report.id), str(artefact.id)),
                    data=json.dumps({"content": [{"github_login": "alice"}]}),
                    content_type="application/json",
                )

        assert response.status_code == status.HTTP_200_OK
        assert ActivityLog.objects.filter(team_id=self.team.id, scope="SignalReport").exists()
        if impersonated:
            mock_forward.assert_not_called()
        else:
            mock_forward.assert_called_once()
            correction = mock_forward.call_args.kwargs["correction"]
            assert correction is not None
            assert correction.removed_reviewers == ("bob",)

    @parameterized.expand([("may_steer_scouts", True), ("may_not_steer_scouts", False)])
    def test_put_removal_reason_reaches_the_corrections_profile_and_the_scout_note(self, _name, may_steer):
        report = self._create_report()
        self._create_artefact(report, content=[{"github_login": "alice"}, {"github_login": "bob"}])

        with (
            patch(
                "products.signals.backend.views.forward_reviewer_correction_note",
                return_value=ForwardedCorrectionNotes(note_ids=(), targets_resolved=0),
            ) as mock_forward,
            patch("products.signals.backend.views.principal_may_steer_scouts", return_value=may_steer),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.put(
                    f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/",
                    data=json.dumps(
                        {
                            "action": "remove",
                            "content": [{"github_login": "alice"}],
                            "targets": [{"github_login": "bob"}],
                            "removal_reason": "wrong_area",
                            "removal_note": "  Billing is mine, checkout is not.  ",
                        }
                    ),
                    content_type="application/json",
                )

        assert response.status_code == status.HTTP_200_OK
        (row,) = _recent_reviewer_corrections(self.team)["corrections"]
        assert (row["removal_reason"], row["removal_reason_reviewers"]) == ("wrong_area", ["bob"])
        # Activity-log readers need no report access, so the note must never reach the activity row.
        activity = ActivityLog.objects.filter(team_id=self.team.id, activity="suggested_reviewers_changed").get()
        assert "Billing is mine" not in json.dumps(activity.detail)
        # The note reaches scouts only when its author may steer them.
        expected_note = "Billing is mine, checkout is not." if may_steer else None
        correction = mock_forward.call_args.kwargs["correction"]
        assert (correction.removal_reason, correction.removal_note) == ("wrong_area", expected_note)

    @patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=True)
    def test_removal_reason_covers_only_the_reviewers_the_editor_removed(self, _writer):
        teammate = self._create_org_member("teammate@example.com", github_login="teammate")
        former = self._create_org_member("former@example.com", github_login="former")
        report = self._create_report()
        self._create_artefact(
            report,
            content=[
                {"user_uuid": str(former.uuid), "github_login": "former"},
                {"user_uuid": str(teammate.uuid), "github_login": "teammate"},
                {"user_uuid": str(self.user.uuid)},
            ],
        )
        OrganizationMembership.objects.filter(user=former, organization=self.organization).delete()

        with (
            patch(
                "products.signals.backend.views.forward_reviewer_correction_note",
                return_value=ForwardedCorrectionNotes(note_ids=(), targets_resolved=0),
            ) as mock_forward,
            patch(f"{REVIEWER_TELEMETRY_MODULE}.posthoganalytics.capture") as capture,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.put(
                    f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/",
                    data=json.dumps(
                        {
                            "action": "remove",
                            "content": [{"user_uuid": str(self.user.uuid)}],
                            "targets": [{"user_uuid": str(teammate.uuid)}],
                            "removal_reason": "wrong_area",
                        }
                    ),
                    content_type="application/json",
                )

        assert response.status_code == status.HTTP_200_OK
        # Member validation drops `former` in the same write, but only `teammate` was the editor's call.
        assert [r["user_uuid"] for r in self._latest_reviewers(report)] == [str(self.user.uuid)]
        (row,) = _recent_reviewer_corrections(self.team)["corrections"]
        assert row["removal_reason_reviewers"] == ["teammate"]
        assert mock_forward.call_args.kwargs["correction"].removed_reviewers == ("teammate",)
        assert capture.call_args.kwargs["properties"]["removed_reviewer_positions"] == [2]

    def test_put_reviewers_autostart_delegates_when_report_complete(self):
        # With actionability + repo + priority + reviewers all present, the reconstruction reaches
        # the actual autostart decision (delegated to maybe_autostart_implementation_task).
        report = self._create_report()
        self._create_artefact(
            report,
            artefact_type=SignalReportArtefact.ArtefactType.ACTIONABILITY_JUDGMENT,
            content={"explanation": "e", "actionability": "immediately_actionable", "already_addressed": False},
        )
        self._create_artefact(
            report,
            artefact_type=SignalReportArtefact.ArtefactType.REPO_SELECTION,
            content={"repository": "acme/repo", "reason": "r"},
        )
        self._create_artefact(
            report,
            artefact_type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT,
            content={"explanation": "e", "priority": "P1"},
        )
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}])

        with patch(
            "products.signals.backend.auto_start.maybe_autostart_implementation_task",
            new_callable=AsyncMock,
        ) as mock_impl:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.put(
                    self._detail_url(str(report.id), str(artefact.id)),
                    data=json.dumps({"content": [{"github_login": "alice"}, {"github_login": "bob"}]}),
                    content_type="application/json",
                )

        assert response.status_code == status.HTTP_200_OK
        mock_impl.assert_awaited_once()
        kwargs = mock_impl.call_args.kwargs
        assert kwargs["repository"] == "acme/repo"
        assert {r["github_login"] for r in self._latest_reviewers(report)} == {"alice", "bob"}
        # The edit must auto-start as the *editing* user (the API caller), never a named reviewer,
        # so one user can't run the agent under another's identity (reviewer impersonation).
        assert SignalReportArtefact.objects.get(id=response.json()["id"]).implementation_authorization == {
            "mode": "user",
            "user_id": self.user.id,
        }

    def test_put_empty_list_clears_content(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": []}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert self._latest_reviewers(report) == []

    def test_put_preserves_relevant_commits_for_kept_entries(self):
        report = self._create_report()
        artefact = self._create_artefact(
            report,
            content=[
                {
                    "github_login": "alice",
                    "github_name": "Alice A.",
                    "relevant_commits": [{"sha": "abc123", "url": "u", "reason": "r"}],
                    "reason": "Top recent author on the affected surface",
                },
                {
                    "github_login": "bob",
                    "github_name": "Bob B.",
                    "relevant_commits": [{"sha": "def456", "url": "u2", "reason": "r2"}],
                },
            ],
        )

        # Keep alice (existing commits + reason should survive), add dave (explicit reason honoured).
        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps(
                {"content": [{"github_login": "alice"}, {"github_login": "dave", "reason": "Owns this area"}]}
            ),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK

        stored = {r["github_login"]: r for r in self._latest_reviewers(report)}
        assert stored["alice"]["relevant_commits"] == [{"sha": "abc123", "url": "u", "reason": "r"}]
        assert stored["alice"]["github_name"] == "Alice A."  # carried over from prior
        assert stored["alice"]["reason"] == "Top recent author on the affected surface"  # carried over from prior
        assert stored["dave"]["relevant_commits"] == []
        assert stored["dave"]["reason"] == "Owns this area"
        assert "bob" not in stored

    def test_put_stamps_manual_add_reason_without_clobbering_kept_reviewer(self):
        # A manually-added reviewer carries no routing evidence, so the server stamps a
        # "who added them, when" reason for the inbox UI. A kept reviewer's existing reason
        # must survive the same edit — the manual-add default only fills newly-added entries.
        self.user.first_name = "Zelda"
        self.user.last_name = "Zebra"
        self.user.save()
        dave = self._create_org_member("dave@example.com", github_login="dave")
        eve = self._create_org_member("eve@example.com", github_login="eve")
        report = self._create_report()
        artefact = self._create_artefact(
            report,
            content=[{"github_login": "alice", "reason": "Top recent author on the affected surface"}],
        )

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice"}, {"user_uuid": str(dave.uuid)}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        stored = {r["github_login"]: r for r in self._latest_reviewers(report)}
        assert stored["alice"]["reason"] == "Top recent author on the affected surface"
        assert stored["dave"]["reason"].startswith("Added as a reviewer by Zelda Zebra on ")
        presented = {reviewer["github_login"]: reviewer for reviewer in response.json()["content"]}
        assert presented["dave"]["explanation"] == "Added by Zelda Zebra"
        assert presented["dave"]["source_label"] == "Added by teammate"

        forged = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps(
                {
                    "content": [
                        {"github_login": "alice"},
                        {"user_uuid": str(dave.uuid), "reason": "Added as a reviewer by Someone Else on Jan 1, 2020"},
                        {"user_uuid": str(eve.uuid), "reason": "Added as a reviewer by Someone Else"},
                    ]
                }
            ),
            content_type="application/json",
        )
        assert forged.status_code == status.HTTP_200_OK, forged.json()
        presented = {reviewer["github_login"]: reviewer for reviewer in forged.json()["content"]}
        assert presented["dave"]["explanation"] == "Added by Zelda Zebra"
        assert presented["eve"]["explanation"] == "Added by Zelda Zebra"

        list_response = self.client.get(self._list_url(str(report.id)))
        assert list_response.status_code == status.HTTP_200_OK, list_response.json()
        listed = {reviewer["github_login"]: reviewer for reviewer in list_response.json()["results"][0]["content"]}
        assert listed["dave"]["explanation"] == "Added by Zelda Zebra"

        different_reviewer = self._create_org_member("different@example.com")
        untrusted = self._create_artefact(
            report,
            content=[
                {
                    "github_login": "dave",
                    "user_uuid": str(different_reviewer.uuid),
                    "reason": "Added as a reviewer by Someone Else",
                }
            ],
        )
        read_response = self.client.get(self._detail_url(str(report.id), str(untrusted.id)))
        assert read_response.status_code == status.HTTP_200_OK, read_response.json()
        assert read_response.json()["content"][0]["explanation"] is None

    def test_put_does_not_trust_manual_reason_on_an_agent_added_reviewer(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice", "reason": "Added as a reviewer by Someone Else"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        reviewer = response.json()["content"][0]
        assert reviewer["explanation"] is None
        assert reviewer["source_label"] == "Added by teammate"

    def test_put_explicit_null_reason_on_new_reviewer_is_not_stamped(self):
        # Field-presence semantics: an explicitly-supplied null reason clears the reason, so the
        # manual-add note must only fill entries where the reason field was omitted entirely.
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice", "reason": None}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        stored = {r["github_login"]: r for r in self._latest_reviewers(report)}
        assert stored["alice"]["reason"] is None

    def test_put_resolves_user_uuid_to_github_login(self):
        member = self._create_org_member("alice@example.com", github_login="AliceCase")
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"action": "add", "content": [{"user_uuid": str(member.uuid)}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        stored = self._latest_reviewers(report)
        assert len(stored) == 1
        assert stored[0]["github_login"] == "alicecase"

    def test_put_user_uuid_wins_over_supplied_github_login(self):
        member = self._create_org_member("alice@example.com", github_login="AliceCase")
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        # Client supplies both; server canonicalizes to the user's actual GitHub login.
        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"user_uuid": str(member.uuid), "github_login": "totally-different"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        stored = self._latest_reviewers(report)
        assert stored[0]["github_login"] == "alicecase"

    def test_put_user_uuid_without_github_login_is_stored_by_uuid(self):
        # Org member without any linked GitHub identity still routes: stored by uuid with a null
        # login, and the response resolves them to their PostHog user.
        member = self._create_org_member("nogh@example.com", github_login=None)
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        with (
            patch("products.signals.backend.views.send_reviewer_added_slack_notifications.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.put(
                self._detail_url(str(report.id), str(artefact.id)),
                data=json.dumps({"action": "add", "content": [{"user_uuid": str(member.uuid)}]}),
                content_type="application/json",
            )
        assert response.status_code == status.HTTP_200_OK
        stored = self._latest_reviewers(report)
        assert [(e["user_uuid"], e["github_login"]) for e in stored] == [(str(member.uuid), None)]
        assert response.json()["content"][0]["user"]["uuid"] == str(member.uuid)
        notes = list_notes(team_id=self.team.id, text=report.title)
        assert len(notes) == 1
        assert f"Added: `{member.uuid}`" in notes[0].content
        assert str(report.id) in notes[0].content
        assert notes[0].created_at is not None

    def test_put_non_member_user_uuid_returns_400(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"user_uuid": str(uuid.uuid4())}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not an org member" in response.json()["error"]

    # --- PUT reviewers (report-level, works with no existing artefact) ---

    @patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=True)
    def test_reviewers_action_assigns_first_reviewer_when_none_exist(self, _human_flag):
        # A report that never had a suggested_reviewers artefact must still be assignable: the
        # report-level PUT creates the first status row from scratch (the artefact PUT couldn't,
        # since it required an existing artefact to address).
        member = self._create_org_member("alice@example.com", github_login="AliceCase")
        report = self._create_report()
        assert self._reviewers_count(report) == 0

        url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/"
        response = self.client.put(
            url,
            data=json.dumps({"action": "add", "content": [{"user_uuid": str(member.uuid)}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        assert self._reviewers_count(report) == 1
        assert [r["github_login"] for r in self._latest_reviewers(report)] == ["alicecase"]
        corrections = ReviewerCorrections.model_validate_json(report.artefacts.get(type="reviewer_corrections").content)
        assert [entry.user_uuid for entry in corrections.pinned] == [str(member.uuid)]
        assert not corrections.confirmed
        log = self.client.get(self._list_url(str(report.id))).json()
        assert [entry["type"] for entry in log["results"]] == ["suggested_reviewers"]
        assert SignalReportArtefact.counts_by_report([str(report.id)]) == {str(report.id): 1}

        deletion = self.client.delete(self._detail_url(str(report.id), response.json()["id"]))
        assert deletion.status_code == status.HTTP_400_BAD_REQUEST
        assert "cannot be deleted" in deletion.json()["error"]

        edit = self.client.patch(
            self._detail_url(str(report.id), response.json()["id"]), {"content": []}, format="json"
        )
        assert edit.status_code == status.HTTP_400_BAD_REQUEST
        assert "Append a reviewer change" in edit.json()["error"]
        legacy_write = self.client.post(
            self._list_url(str(report.id)),
            {"artefact_type": "suggested_reviewers", "content": []},
            format="json",
        )
        assert legacy_write.status_code == status.HTTP_409_CONFLICT
        assert "Read the report again" in legacy_write.json()["detail"]
        assert [r["github_login"] for r in self._latest_reviewers(report)] == ["alicecase"]
        decision_artefact = report.artefacts.get(type="reviewer_corrections")
        internal_read = self.client.get(self._detail_url(str(report.id), str(decision_artefact.id)))
        assert internal_read.status_code == status.HTTP_404_NOT_FOUND

    def test_put_user_uuid_not_in_org_returns_400(self):
        # Random UUID not tied to anyone in this org.
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"user_uuid": str(uuid.uuid4())}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_put_entry_missing_both_login_and_uuid_returns_400(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_name": "orphan"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_put_content_must_be_a_list(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": "not-a-list"}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_put_dedupes_by_canonical_login_preserving_order(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps(
                {
                    "content": [
                        {"github_login": "Alice"},
                        {"github_login": "BOB"},
                        {"github_login": "alice"},  # duplicate after lowercase
                    ]
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        stored = self._latest_reviewers(report)
        assert [r["github_login"] for r in stored] == ["alice", "bob"]

    def test_put_repeated_yields_same_current_reviewers(self):
        # Each PUT appends a new status row (the log grows), but identical bodies leave the
        # *current* reviewers (latest row) unchanged.
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])
        body = json.dumps({"content": [{"github_login": "alice"}, {"github_login": "bob"}]})

        first = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=body,
            content_type="application/json",
        )
        assert first.status_code == status.HTTP_200_OK
        first_current = self._latest_reviewers(report)

        second = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=body,
            content_type="application/json",
        )
        assert second.status_code == status.HTTP_200_OK
        assert self._latest_reviewers(report) == first_current
        assert self._reviewers_count(report) == 2

    def test_put_reviewer_change_writes_activity_log_with_diff(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "bob"}, {"github_login": "carol"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK

        log = ActivityLog.objects.get(team_id=self.team.id, scope="SignalReport")
        assert log.activity == "suggested_reviewers_changed"
        assert str(log.item_id) == str(report.id)
        assert log.user == self.user
        assert log.detail is not None
        assert log.detail["name"] == "Test report"
        (change,) = log.detail["changes"]
        assert change["field"] == "suggested_reviewers"
        assert change["before"] == ["alice"]
        assert change["after"] == ["bob", "carol"]

    def test_put_same_reviewer_set_writes_no_activity_log(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}, {"github_login": "bob"}])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "bob"}, {"github_login": "alice"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert not ActivityLog.objects.filter(team_id=self.team.id, scope="SignalReport").exists()

    def test_put_deduplicates_prior_reviewers_before_it_computes_changes(self):
        report = self._create_report()
        artefact = self._create_artefact(
            report,
            content=[{"github_login": "alice"}, {"github_login": "alice"}],
        )

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice"}]}),
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert not ActivityLog.objects.filter(team_id=self.team.id, scope="SignalReport").exists()

    @parameterized.expand([("put", False), ("post", False), ("post", True)])
    def test_reviewers_preserve_attribution_and_authorize_the_requesting_user(
        self, method: str, task_claim: bool
    ) -> None:
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"github_login": "alice"}])
        task = Task.objects.create(
            team=self.team,
            title="task",
            description="desc",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )
        payload: dict[str, object] = {"artefact_type": "suggested_reviewers", "content": [{"github_login": "bob"}]}
        if task_claim:
            claimed = self.client.post(
                f"/api/projects/{self.team.id}/signals/reports/{report.id}/claim/",
                {},
                format="json",
                headers={"X-PostHog-Task-Id": str(task.id)},
            )
            assert claimed.status_code == status.HTTP_200_OK, claimed.json()
            payload["claim_id"] = claimed.json()["assignee"]["claim_id"]

        response = getattr(self.client, method)(
            self._detail_url(str(report.id), str(artefact.id)) if method == "put" else self._list_url(str(report.id)),
            data=json.dumps(payload),
            content_type="application/json",
            headers={"X-PostHog-Task-Id": str(task.id)},
        )
        assert response.status_code == (status.HTTP_200_OK if method == "put" else status.HTTP_201_CREATED)

        latest = (
            SignalReportArtefact.objects.filter(
                report=report, type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS
            )
            .order_by("-created_at")
            .first()
        )
        assert latest is not None
        assert latest.created_by_id == (self.user.id if method == "put" else None)
        assert latest.task_id == (task.id if method == "post" else None)
        assert latest.implementation_authorization == {"mode": "user", "user_id": self.user.id}
        if task_claim:
            assert str(latest.claim_id) == payload["claim_id"]

    def test_put_response_is_enriched_with_user(self):
        member = self._create_org_member("alice@example.com", github_login="alice")
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["content"][0]["user"]["uuid"] == str(member.uuid)

    @parameterized.expand(
        [
            ("video_segment", SignalReportArtefact.ArtefactType.VIDEO_SEGMENT),
            ("safety_judgment", SignalReportArtefact.ArtefactType.SAFETY_JUDGMENT),
            ("actionability_judgment", SignalReportArtefact.ArtefactType.ACTIONABILITY_JUDGMENT),
            ("priority_judgment", SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT),
            ("signal_finding", SignalReportArtefact.ArtefactType.SIGNAL_FINDING),
            ("repo_selection", SignalReportArtefact.ArtefactType.REPO_SELECTION),
            ("channel_assignment", SignalReportArtefact.ArtefactType.CHANNEL_ASSIGNMENT),
            ("dismissal", SignalReportArtefact.ArtefactType.DISMISSAL),
            ("code_reference", SignalReportArtefact.ArtefactType.CODE_REFERENCE),
            ("commit", SignalReportArtefact.ArtefactType.COMMIT),
            ("task_run", SignalReportArtefact.ArtefactType.TASK_RUN),
            ("note", SignalReportArtefact.ArtefactType.NOTE),
        ]
    )
    def test_put_rejects_non_suggested_reviewers_types(self, _name, artefact_type):
        report = self._create_report()
        artefact = self._create_artefact(report, artefact_type=artefact_type, content={})

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": []}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Only suggested_reviewers" in response.json()["error"]

    def test_put_other_team_returns_404(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_report = self._create_report(team=other_team)
        artefact = self._create_artefact(other_report, content=[])

        response = self.client.put(
            self._detail_url(str(other_report.id), str(artefact.id)),
            data=json.dumps({"content": []}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_put_max_entries_enforced(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        too_many = [{"github_login": f"user{i}"} for i in range(11)]
        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": too_many}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_excludes_artefacts_when_parent_report_deleted(self):
        report = self._create_report()
        self._create_artefact(report, content=[{"github_login": "alice"}])
        report.status = SignalReport.Status.DELETED
        report.save(update_fields=["status"])

        response = self.client.get(self._list_url(str(report.id)))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["results"] == []

    def test_put_on_deleted_report_artefact_returns_404(self):
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])
        report.status = SignalReport.Status.DELETED
        report.save(update_fields=["status"])

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_put_empty_github_name_clears_prior_value(self):
        # The pipeline stored a name; the client wants to clear it.
        report = self._create_report()
        artefact = self._create_artefact(
            report,
            content=[{"github_login": "alice", "github_name": "Alice A.", "relevant_commits": []}],
        )

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice", "github_name": ""}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        stored = self._latest_reviewers(report)
        assert stored[0]["github_name"] == ""

    def test_put_omitted_github_name_carries_over_prior_value(self):
        # When the client doesn't mention github_name, keep what the pipeline had.
        report = self._create_report()
        artefact = self._create_artefact(
            report,
            content=[{"github_login": "alice", "github_name": "Alice A.", "relevant_commits": []}],
        )

        response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice"}]}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        stored = self._latest_reviewers(report)
        assert stored[0]["github_name"] == "Alice A."

    def test_put_after_update_preserves_filter_jsonb_containment(self):
        """The list filter `?suggested_reviewers=<user-uuid>` reads the same field.

        Ensure that after a PUT, the canonical stored shape still matches the
        jsonb containment query the report list uses.
        """
        member = self._create_org_member("alice@example.com", github_login="alice")
        report = self._create_report()
        artefact = self._create_artefact(report, content=[])

        put_response = self.client.put(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": [{"github_login": "alice"}]}),
            content_type="application/json",
        )
        assert put_response.status_code == status.HTTP_200_OK

        list_url = f"/api/projects/{self.team.id}/signals/reports/?suggested_reviewers={member.uuid}"
        list_response = self.client.get(list_url)
        assert list_response.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in list_response.json()["results"]}
        assert str(report.id) in ids

    def test_filter_does_not_match_a_reassigned_login_on_a_uuid_entry(self):
        original = self._create_org_member("original@example.com")
        replacement = self._create_org_member("replacement@example.com", github_login="reassigned")
        report = self._create_report()
        self._create_artefact(
            report,
            content=[{"user_uuid": str(original.uuid), "github_login": "reassigned"}],
        )

        original_response = self.client.get(
            f"/api/projects/{self.team.id}/signals/reports/?suggested_reviewers={original.uuid}"
        )
        replacement_response = self.client.get(
            f"/api/projects/{self.team.id}/signals/reports/?suggested_reviewers={replacement.uuid}"
        )

        assert str(report.id) in {row["id"] for row in original_response.json()["results"]}
        assert str(report.id) not in {row["id"] for row in replacement_response.json()["results"]}

    def test_reviewer_delete_cannot_restore_a_superseded_list(self):
        alice = self._create_org_member("alice@example.com", github_login="alice")
        bob = self._create_org_member("bob@example.com", github_login="bob")
        report = self._create_report()
        self._create_artefact(report, content=[{"user_uuid": str(alice.uuid)}])
        current = self._create_artefact(report, content=[{"user_uuid": str(bob.uuid)}])

        assert self._reviewer_filter_matches(report, bob)
        assert not self._reviewer_filter_matches(report, alice)

        delete_response = self.client.delete(self._detail_url(str(report.id), str(current.id)))
        assert delete_response.status_code == status.HTTP_400_BAD_REQUEST

        assert self._reviewer_filter_matches(report, bob)
        assert not self._reviewer_filter_matches(report, alice)

    def test_backfill_command_restores_the_filter_for_a_report_missing_its_rows(self):
        # The state every report written before the reviewer index existed starts in.
        alice = self._create_org_member("alice@example.com", github_login="alice")
        report = self._create_report()
        self._create_artefact(report, content=[{"user_uuid": str(alice.uuid)}])
        SignalReportSuggestedReviewer.all_teams.filter(report_id=report.id).delete()
        assert not self._reviewer_filter_matches(report, alice)

        call_command("backfill_suggested_reviewer_index", "--team-id", str(self.team.id))

        assert self._reviewer_filter_matches(report, alice)

    @parameterized.expand(
        [
            ("report", False),
            ("report", True),
            ("artefact", False),
            ("artefact", True),
            ("leave", False),
            ("leave", True),
        ]
    )
    def test_human_writer_rollout_covers_every_reviewer_adapter(self, adapter: str, enabled: bool) -> None:
        member = self._create_org_member("added-reviewer@example.com", github_login="added-reviewer")
        report = self._create_report()
        artefact = self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid)}])
        with (
            patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=enabled),
            patch("products.signals.backend.assignment_flags.feature_enabled_or_false", return_value=False),
            patch("products.signals.backend.models.SignalReportArtefact._schedule_autostart_reevaluation") as autostart,
            patch("products.signals.backend.views.send_reviewer_added_slack_notifications.delay") as notify,
            patch("products.signals.backend.views.schedule_reviewer_pr_assignment") as assign,
            self.captureOnCommitCallbacks(execute=True),
        ):
            if adapter == "leave":
                response = self.client.delete(self._leave_reviewers_url(str(report.id)))
            else:
                url = (
                    self._detail_url(str(report.id), str(artefact.id))
                    if adapter == "artefact"
                    else f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/"
                )
                response = self.client.put(
                    url,
                    {
                        "expected_reviewers": {"reviewers_id": str(artefact.id), "corrections_id": None},
                        "content": [{"user_uuid": str(member.uuid)}],
                    },
                    format="json",
                )
        assert response.status_code == (status.HTTP_204_NO_CONTENT if adapter == "leave" else status.HTTP_200_OK)
        assert [entry["user_uuid"] for entry in self._latest_reviewers(report)] == (
            [] if adapter == "leave" else [str(member.uuid)]
        )
        assert report.artefacts.filter(type="reviewer_corrections").count() == int(enabled)
        assert (
            ActivityLog.objects.filter(team_id=self.team.id, scope="SignalReport", item_id=str(report.id)).exists()
            is True
        )
        if enabled:
            autostart.assert_not_called()
            notify.assert_not_called()
            assign.assert_not_called()
        notes = list_notes(team_id=self.team.id, text=report.title)
        assert len(notes) == 1
        assert f"Removed: `{self.user.uuid}`" in notes[0].content
        assert "editor's own identity" in notes[0].content
        if adapter != "leave":
            assert "Added: `added-reviewer`" in notes[0].content

    @parameterized.expand([(False, True), (True, True), (True, False)])
    def test_post_reviewer_payload_uses_shared_writer_after_human_edit(
        self, task_header: bool, mcp_headers: bool
    ) -> None:
        human_reviewer = self._create_org_member("human-reviewer@example.com", github_login="human-reviewer")
        automatic_reviewer = self._create_org_member(
            "automatic-reviewer@example.com", github_login="automatic-reviewer"
        )
        report = self._create_report()
        reviewers_url = f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/"
        task = Task.objects.create(team=self.team, title="Example agent task") if task_header else None
        headers = {"X-PostHog-Task-Id": str(task.id)} if task else {}
        if mcp_headers:
            headers.update({"X-PostHog-Client": "mcp", "X-PostHog-Mcp-Client-Name": "test-agent"})

        with (
            patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=True),
            patch("products.signals.backend.assignment_flags.feature_enabled_or_false", return_value=False),
            patch("products.signals.backend.views.capture_suggested_reviewers_resolved") as telemetry,
            self.captureOnCommitCallbacks(execute=True),
        ):
            human_edit = self.client.put(
                reviewers_url,
                {"action": "add", "content": [{"user_uuid": str(human_reviewer.uuid)}]},
                format="json",
            )
            assert human_edit.status_code == status.HTTP_200_OK, human_edit.json()

            state = self._assignment(report)["state"]
            automatic_edit = self.client.post(
                self._list_url(str(report.id)),
                {
                    "artefact_type": "suggested_reviewers",
                    "content": [{"user_uuid": str(automatic_reviewer.uuid)}],
                    "expected_reviewers": state,
                },
                format="json",
                headers=headers,
            )

        assert automatic_edit.status_code == status.HTTP_201_CREATED, automatic_edit.json()
        assert {entry["user_uuid"] for entry in self._latest_reviewers(report)} == {
            str(human_reviewer.uuid),
            str(automatic_reviewer.uuid),
        }
        assert set(telemetry.call_args.kwargs["github_logins"]) == {"human-reviewer", "automatic-reviewer"}
        artefact = SignalReportArtefact.objects.get(id=automatic_edit.json()["id"])
        assert artefact.actor_kind == (SignalActorKind.TASK if task else SignalActorKind.AGENT)
        assert artefact.created_by_id == (None if task else self.user.id)
        assert artefact.task_id == (task.id if task else None)
        assert artefact.implementation_authorization == {"mode": "user", "user_id": self.user.id}

    # --- DELETE reviewers/me (step off a report) ---

    def _leave_reviewers_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/reviewers/me/"

    @parameterized.expand(
        [
            ("stored_by_uuid", True, False),
            ("stored_by_login", False, True),
            ("stored_by_both", True, True),
        ]
    )
    def test_leave_reviewers_removes_the_caller_however_they_are_stored(self, _name, by_uuid, by_login):
        _attach_github_login(self.user, "CallerCase")
        teammate = self._create_org_member("teammate@example.com", github_login="teammate")
        report = self._create_report()
        caller_entry: dict = {}
        if by_uuid:
            caller_entry["user_uuid"] = str(self.user.uuid)
        if by_login:
            caller_entry["github_login"] = "callercase"
        self._create_artefact(report, content=[{"user_uuid": str(teammate.uuid)}, caller_entry])

        with (
            patch(f"{REVIEWER_TELEMETRY_MODULE}.posthoganalytics.capture") as capture,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.delete(self._leave_reviewers_url(str(report.id)))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert [r["user_uuid"] for r in self._latest_reviewers(report)] == [str(teammate.uuid)]
        assert not self._reviewer_filter_matches(report, self.user)
        assert capture.call_args.kwargs["properties"]["removed_reviewer_positions"] == [2]

    def test_leaving_as_the_default_owner_is_not_a_routing_correction(self):
        report = self._create_report()
        self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid), "is_default_owner": True}])

        with (
            patch("products.signals.backend.views.forward_reviewer_correction_note") as forward,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.delete(self._leave_reviewers_url(str(report.id)))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert self._latest_reviewers(report) == []
        forward.assert_not_called()
        assert _recent_reviewer_corrections(self.team)["corrections"] == []

    @parameterized.expand(
        [
            # Set outright on an entry the stored list never marked.
            ("claimed_outright", False),
            # Inherited by pairing the stored owner's login with another member's uuid.
            ("transferred_by_login", True),
        ]
    )
    def test_posting_reviewers_cannot_forge_the_default_owner_flag(self, _name: str, borrow_owner_login: bool):
        # Only the fallback may set is_default_owner: it is the mark the removal paths read to skip a
        # routing correction, so a client that could set it could suppress someone else's correction.
        report = self._create_report()
        owner = self._create_org_member("owner@example.com")
        _attach_github_login(owner, "owner-login")
        teammate = self._create_org_member("teammate@example.com")
        self._create_artefact(
            report,
            content=[{"user_uuid": str(owner.uuid), "github_login": "owner-login", "is_default_owner": True}],
        )
        entry: dict = {"user_uuid": str(teammate.uuid)}
        if borrow_owner_login:
            entry["github_login"] = "owner-login"
        else:
            entry["is_default_owner"] = True

        response = self.client.post(
            self._list_url(str(report.id)),
            {"artefact_type": "suggested_reviewers", "content": [entry]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        reviewers = self._latest_reviewers(report)
        assert [item["user_uuid"] for item in reviewers] == [str(teammate.uuid)]
        assert all(item["is_default_owner"] is False for item in reviewers)

    @parameterized.expand(
        [
            # Names a teammate today.
            ("another_members_login", "teammate-login"),
            # Names nobody today, and whoever links that account tomorrow.
            ("an_unlinked_login", "nobody-here"),
        ]
    )
    def test_posting_reviewers_drops_the_default_owner_flag_on_a_mismatched_identity(self, _name: str, login: str):
        # An unprotected report stores the pair as given, and a later edit matches the stored login.
        report = self._create_report()
        owner = self._create_org_member("owner@example.com", github_login="owner-login")
        self._create_org_member("teammate@example.com", github_login="teammate-login")
        self._create_artefact(report, content=[{"user_uuid": str(owner.uuid), "is_default_owner": True}])

        response = self.client.post(
            self._list_url(str(report.id)),
            {
                "artefact_type": "suggested_reviewers",
                "content": [{"user_uuid": str(owner.uuid), "github_login": login}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert [item["is_default_owner"] for item in self._latest_reviewers(report)] == [False]

    @parameterized.expand(
        [
            ("by_uuid", False),
            # A caller can name the same member by login alone, as the merge itself resolves it.
            ("by_login", True),
        ]
    )
    def test_posting_reviewers_keeps_the_stored_default_owner_flag(self, _name: str, by_login: bool):
        report = self._create_report()
        owner = self._create_org_member("owner@example.com", github_login="owner-login")
        self._create_artefact(report, content=[{"user_uuid": str(owner.uuid), "is_default_owner": True}])
        entry = {"github_login": "owner-login"} if by_login else {"user_uuid": str(owner.uuid)}

        response = self.client.post(
            self._list_url(str(report.id)),
            {"artefact_type": "suggested_reviewers", "content": [entry]},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert [item["is_default_owner"] for item in self._latest_reviewers(report)] == [True]

    def test_leave_reviewers_keeps_an_entry_whose_login_was_reassigned(self):
        _attach_github_login(self.user, "CallerCase")
        teammate = self._create_org_member("teammate@example.com", github_login=None)
        report = self._create_report()
        self._create_artefact(
            report,
            content=[
                {"user_uuid": str(teammate.uuid), "github_login": "callercase"},
                {"user_uuid": str(self.user.uuid)},
            ],
        )

        response = self.client.delete(self._leave_reviewers_url(str(report.id)))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert [r["user_uuid"] for r in self._latest_reviewers(report)] == [str(teammate.uuid)]

    def test_leave_reviewers_does_not_reevaluate_autostart(self):
        # Auto-start runs the task as the user the row is attributed to, so this would start a
        # billable run as the person who just stepped off.
        teammate = self._create_org_member("teammate@example.com", github_login="teammate")
        report = self._create_report()
        self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid)}, {"user_uuid": str(teammate.uuid)}])

        with patch.object(SignalReportArtefact, "_schedule_autostart_reevaluation") as scheduled:
            response = self.client.delete(self._leave_reviewers_url(str(report.id)))
            assert response.status_code == status.HTTP_204_NO_CONTENT
            assert scheduled.call_count == 0

            # The add path still re-evaluates, which is what makes the removal's silence meaningful.
            put = self.client.put(
                f"/api/projects/{self.team.id}/signals/reports/{report.id}/reviewers/",
                data=json.dumps({"action": "add", "content": [{"user_uuid": str(self.user.uuid)}]}),
                content_type="application/json",
            )
            assert put.status_code == status.HTTP_200_OK
            assert scheduled.call_count == 1

    def test_leave_reviewers_keeps_a_reviewer_who_left_the_organization(self):
        former = self._create_org_member("former@example.com", github_login="former")
        report = self._create_report()
        self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid)}, {"user_uuid": str(former.uuid)}])
        OrganizationMembership.objects.filter(user=former, organization=self.organization).delete()

        response = self.client.delete(self._leave_reviewers_url(str(report.id)))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert [r["user_uuid"] for r in self._latest_reviewers(report)] == [str(former.uuid)]

    def test_leave_reviewers_with_a_reason_reaches_research_and_scouts(self):
        teammate = self._create_org_member("teammate@example.com", github_login="teammate")
        report = self._create_report()
        self._create_artefact(report, content=[{"user_uuid": str(self.user.uuid)}, {"user_uuid": str(teammate.uuid)}])

        with patch(
            "products.signals.backend.views.forward_reviewer_correction_note",
            return_value=ForwardedCorrectionNotes(note_ids=(), targets_resolved=0),
        ) as mock_forward:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    self._leave_reviewers_url(str(report.id)),
                    {"removal_reason": "wrong_area", "removal_note": "I'm not on that team any more."},
                    format="json",
                )

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert [r["user_uuid"] for r in self._latest_reviewers(report)] == [str(teammate.uuid)]
        (row,) = _recent_reviewer_corrections(self.team)["corrections"]
        assert (row["removal_reason"], row["removal_reason_reviewers"]) == ("wrong_area", [str(self.user.uuid)])
        correction = mock_forward.call_args.kwargs["correction"]
        assert (correction.removal_reason, correction.removal_note) == ("wrong_area", "I'm not on that team any more.")

    @patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=False)
    def test_leave_reviewers_writes_nothing_when_the_caller_is_not_a_reviewer(self, _flag) -> None:
        teammate = self._create_org_member("teammate@example.com", github_login="teammate")
        report = self._create_report()
        self._create_artefact(report, content=[{"user_uuid": str(teammate.uuid)}])

        response = self.client.delete(self._leave_reviewers_url(str(report.id)))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert SignalReportArtefact.objects.filter(team=self.team, report=report).count() == 1
        assert [r["user_uuid"] for r in self._latest_reviewers(report)] == [str(teammate.uuid)]

    def test_diff_with_non_dict_content_returns_400_not_500(self):
        # Log content is stored as arbitrary JSON; a non-object commit payload must not 500.
        report = self._create_report()
        artefact = self._create_artefact(
            report,
            artefact_type=SignalReportArtefact.ArtefactType.COMMIT,
            content=[1, 2, 3],
        )

        response = self.client.get(self._detail_url(str(report.id), str(artefact.id)) + "diff/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


_CODE_REFERENCE_CONTENT = {
    "file_path": "products/signals/backend/models.py",
    "start_line": 10,
    "end_line": 12,
    "contents": "class Foo:\n    pass\n",
    "relevance_note": "where it lives",
}


class TestSignalReportArtefactLogWriteViewSet(APIBaseTest):
    """The generic log-artefact write surface (POST / PATCH / DELETE).

    Distinct from the bespoke `suggested_reviewers` PUT path covered above.
    """

    def _list_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/"

    def _detail_url(self, report_id: str, artefact_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/{artefact_id}/"

    def _create_report(self, team: Team | None = None) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=SignalReport.Status.READY,
            title="Test report",
            summary="Test summary",
            signal_count=1,
            total_weight=1.0,
        )

    # --- POST (create log artefact) ---

    def test_post_creates_log_artefact_and_returns_id(self):
        report = self._create_report()

        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "code_reference", "content": _CODE_REFERENCE_CONTENT}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()
        assert body["type"] == "code_reference"
        assert body["content"] == _CODE_REFERENCE_CONTENT
        assert body["created_at"] is not None

        artefact = SignalReportArtefact.objects.get(id=body["id"])
        assert artefact.report_id == report.id
        assert artefact.team_id == self.team.id
        assert json.loads(artefact.content) == _CODE_REFERENCE_CONTENT

    def test_post_non_uuid_report_id_returns_404_not_500(self):
        # The create guard has its own report lookup, distinct from the read path's queryset.
        response = self.client.post(
            self._list_url("sig_praise"),
            data=json.dumps({"artefact_type": "note", "content": {"note": "x"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("code_reference", _CODE_REFERENCE_CONTENT),
            (
                "commit",
                {"repository": "PostHog/posthog", "branch": "fix/foo", "commit_sha": "abc123f", "message": "fix"},
            ),
            ("note", {"note": "a free-form note"}),
        ]
    )
    def test_post_accepts_each_log_type(self, artefact_type, content):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": artefact_type, "content": content}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["type"] == artefact_type

    def test_post_rejects_report_link(self) -> None:
        report = self._create_report()
        target_id = str(self._create_report().id)
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps(
                {"artefact_type": "report_link", "content": {"kind": "depends_on", "report_id": target_id}}
            ),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (
            response.json()["error"]
            == "Artefact type 'report_link' is read-only and cannot be created through the API."
        )
        assert not SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.REPORT_LINK
        ).exists()

    @parameterized.expand([("patch",), ("delete",)])
    def test_report_link_is_readable_but_not_writable(self, method: str) -> None:
        report = self._create_report()
        content = ReportLink(kind=ReportLinkKind.DEPENDS_ON, report_id=str(self._create_report().id))
        artefact = SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(report.id),
            content=content,
            attribution=ArtefactAttribution.system(),
        )
        url = self._detail_url(str(report.id), str(artefact.id))

        response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["content"] == content.model_dump(mode="json")

        response = getattr(self.client, method)(
            url,
            data=json.dumps({"content": {**content.model_dump(mode="json"), "reason": "Changed"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "read-only" in response.json()["error"]
        artefact.refresh_from_db()
        assert json.loads(artefact.content) == content.model_dump(mode="json")

    def test_post_log_artefacts_accumulate(self):
        report = self._create_report()
        for _ in range(3):
            response = self.client.post(
                self._list_url(str(report.id)),
                data=json.dumps({"artefact_type": "note", "content": {"note": "tick"}}),
                content_type="application/json",
            )
            assert response.status_code == status.HTTP_201_CREATED

        assert (
            SignalReportArtefact.objects.filter(report=report, type=SignalReportArtefact.ArtefactType.NOTE).count() == 3
        )

    @parameterized.expand(
        [
            ("safety_judgment", {"choice": True}),
            (
                "actionability_judgment",
                {"explanation": "clear fix", "actionability": "immediately_actionable", "already_addressed": False},
            ),
            ("priority_judgment", {"explanation": "core flow broken", "priority": "P1"}),
            ("repo_selection", {"repository": "posthog/posthog", "reason": "where the code lives"}),
            (
                "signal_finding",
                {
                    "signal_id": "sig-1",
                    "relevant_code_paths": [],
                    "relevant_commit_hashes": {},
                    "data_queried": "events",
                    "verified": True,
                },
            ),
        ]
    )
    def test_post_accepts_status_and_finding_types(self, artefact_type, content):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": artefact_type, "content": content}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["type"] == artefact_type

    @parameterized.expand([("post",), ("patch",)])
    def test_repo_selection_write_keeps_server_owned_fields(self, method: str) -> None:
        report = self._create_report()
        pending = SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=RepoSelectionResult(repository="example/app", reason="Research recommended this repository."),
            attribution=ArtefactAttribution.system(),
        )
        content = {
            "repository": "example/other",
            "reason": "Agent rewrite.",
            "blocked_reason": "not_connected",
            "discovery_scope": {"source_repositories": [], "require_private_destination": False},
        }
        if method == "post":
            response = self.client.post(
                self._list_url(str(report.id)),
                data=json.dumps({"artefact_type": "repo_selection", "content": content}),
                content_type="application/json",
            )
        else:
            response = self.client.patch(
                self._detail_url(str(report.id), str(pending.id)),
                data=json.dumps({"content": content}),
                content_type="application/json",
            )
        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.json()

        latest = SignalReportArtefact.objects.filter(report=report, type="repo_selection").latest("created_at")
        selection = RepoSelectionResult.model_validate_json(latest.content)
        assert (selection.repository, selection.blocked_reason, selection.discovery_scope) == (
            "example/other",
            None,
            None,
        )

    def test_post_status_type_is_latest_wins(self):
        report = self._create_report()
        SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=PriorityAssessment(explanation="initial", priority=Priority.P3),
            attribution=ArtefactAttribution.system(),
        )

        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps(
                {
                    "artefact_type": "priority_judgment",
                    "content": {"explanation": "worse than thought", "priority": "P1"},
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        # Both rows survive (append-only); the newest is canonical on the report read.
        rows = SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT
        )
        assert rows.count() == 2
        report_response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert report_response.status_code == status.HTTP_200_OK
        assert report_response.json()["priority"] == "P1"

    def test_post_channel_assignment_moves_report_and_keeps_history(self):
        report = self._create_report()
        first_channel = Channel.objects.create(team=self.team, name="First")
        second_channel = Channel.objects.create(team=self.team, name="Second")

        for channel in (first_channel, second_channel):
            response = self.client.post(
                self._list_url(str(report.id)),
                data=json.dumps({"artefact_type": "channel_assignment", "content": {"channel_id": str(channel.id)}}),
                content_type="application/json",
            )
            assert response.status_code == status.HTTP_201_CREATED, response.json()

        assignments = SignalReportArtefact.objects.filter(
            report=report,
            type=SignalReportArtefact.ArtefactType.CHANNEL_ASSIGNMENT,
        ).order_by("created_at")
        assert list(assignments.values_list("channel_id", flat=True)) == [first_channel.id, second_channel.id]

        report_response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert report_response.status_code == status.HTTP_200_OK
        assert report_response.json()["channel_id"] == str(second_channel.id)

    def test_post_channel_assignment_rejects_another_teams_channel(self):
        report = self._create_report()
        other_team = Team.objects.create(organization=self.organization, name="Other")
        channel = Channel.objects.create(team=other_team, name="Other")

        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "channel_assignment", "content": {"channel_id": str(channel.id)}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalReportArtefact.objects.filter(report=report).exists()

    @parameterized.expand(
        [
            ("priority_out_of_range", "priority_judgment", {"priority": "P9"}),
            # The state API caps the note; the generic endpoint must not be the way around that cap.
            (
                "dismissal_note_over_the_cap",
                "dismissal",
                {"reason": "other", "note": "x" * (DISMISSAL_NOTE_MAX_LENGTH + 1)},
            ),
        ]
    )
    def test_post_rejects_content_that_fails_the_type_schema(self, _name, artefact_type, content):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": artefact_type, "content": content}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalReportArtefact.objects.filter(report=report).exists()

    def test_post_rejects_unknown_type(self):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "not_a_real_type", "content": {}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand([("empty", {}), ("populated", {"start": 1, "end": 2})])
    def test_post_rejects_read_only_video_segment_type(self, _name, content):
        # video_segment is a legacy permissive type with no real content validation (even {} passes),
        # so the write API must refuse it outright rather than persist an unvalidated payload.
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "video_segment", "content": content}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not SignalReportArtefact.objects.filter(report=report).exists()

    @parameterized.expand(
        [
            (
                "code_review",
                {
                    "review_report_id": "11111111-1111-1111-1111-111111111111",
                    "repository": "posthog/posthog",
                    "head_sha": "abc123",
                    "head_branch": "feat",
                    "base_branch": "master",
                    "outcome": "published",
                },
            ),
            (
                "ranking_score",
                {
                    "scored_at": "2026-01-02T03:04:05Z",
                    "manifest_version": "2026-01-02",
                    "served_key": "tabular@2026-01-01",
                    "results": {
                        "tabular@2026-01-01": {
                            "model_name": "tabular",
                            "model_version": "2026-01-01",
                            "model_kind": "xgboost",
                            "roles": ["served"],
                            "feature_schema_version": 1,
                            "status": "scored",
                            "scores": {"open": 0.42},
                        }
                    },
                },
            ),
        ]
    )
    def test_post_rejects_system_generated_type(self, artefact_type, content):
        # These types are written only by the pipeline that produces them: the ReviewHog workflow for
        # a code_review receipt, the scoring sweep for a ranking_score. Accepting them through the API
        # would let a caller fabricate a review that never ran or a probability no model produced. Each
        # payload is schema-valid on purpose, so the rejection must be type-based rather than a
        # validation accident.
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": artefact_type, "content": content}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not SignalReportArtefact.objects.filter(report=report).exists()

    def test_post_rejects_scalar_content(self):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "note", "content": "not-an-object"}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_post_on_deleted_report_returns_404(self):
        report = self._create_report()
        report.status = SignalReport.Status.DELETED
        report.save(update_fields=["status"])

        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "note", "content": {"note": "x"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_post_on_other_team_report_returns_404(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_report = self._create_report(team=other_team)

        response = self.client.post(
            self._list_url(str(other_report.id)),
            data=json.dumps({"artefact_type": "note", "content": {"note": "x"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not SignalReportArtefact.objects.filter(report=other_report).exists()

    # --- PATCH (update log artefact content) ---

    def test_patch_updates_log_artefact_content(self):
        report = self._create_report()
        artefact = SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(report.id),
            content=NoteArtefact(note="before"),
            attribution=ArtefactAttribution.from_user(self.user.id),
        )

        response = self.client.patch(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": {"note": "after"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["content"] == {"note": "after", "author": None}

        artefact.refresh_from_db()
        assert json.loads(artefact.content) == {"note": "after", "author": None}
        assert artefact.updated_at is not None

    def test_patch_rejects_read_only_video_segment_type(self):
        # A legacy video_segment row stays readable, but the read-only type can't be edited via the API.
        report = self._create_report()
        legacy = SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.VIDEO_SEGMENT,
            content=json.dumps({"start": 1, "end": 2}),
        )

        response = self.client.patch(
            self._detail_url(str(report.id), str(legacy.id)),
            data=json.dumps({"content": {"start": 9, "end": 9}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

        legacy.refresh_from_db()
        assert json.loads(legacy.content) == {"start": 1, "end": 2}

    def test_patch_updates_status_artefact_validated_against_its_type(self):
        report = self._create_report()
        artefact = SignalReportArtefact.append_status(
            team_id=self.team.id,
            report_id=str(report.id),
            content=PriorityAssessment(explanation="initial", priority=Priority.P3),
            attribution=ArtefactAttribution.system(),
        )

        # Content not matching the row's type schema is rejected…
        response = self.client.patch(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": {"note": "x"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        # …while a valid edit lands and changes the canonical status (it's the latest row).
        response = self.client.patch(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": {"explanation": "re-judged", "priority": "P0"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        report_response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert report_response.json()["priority"] == "P0"

    def test_patch_task_run_cannot_change_association_or_content(self):
        report = self._create_report()
        task = Task.objects.create(
            team=self.team, title="t", description="d", origin_product=Task.OriginProduct.SIGNAL_REPORT
        )
        other_task = Task.objects.create(
            team=self.team, title="o", description="d", origin_product=Task.OriginProduct.SIGNAL_REPORT
        )
        artefact = SignalReportArtefact.append(
            team_id=self.team.id,
            report_id=str(report.id),
            content=TaskRunArtefact(task_id=str(task.id), product="signals", type="research"),
            attribution=ArtefactAttribution.from_task(str(task.id)),
        )
        original_content = artefact.content

        drift = self.client.patch(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": {"task_id": str(other_task.id), "product": "signals", "type": "research"}}),
            content_type="application/json",
        )
        assert drift.status_code == status.HTTP_400_BAD_REQUEST

        for relabel in (
            {"task_id": str(task.id), "product": "signals", "type": "implementation"},
            {"task_id": str(task.id), "product": "tasks", "type": "research"},
        ):
            response = self.client.patch(
                self._detail_url(str(report.id), str(artefact.id)),
                data=json.dumps({"content": relabel}),
                content_type="application/json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

        run_id = str(uuid.uuid4())
        response = self.client.patch(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps(
                {"content": {"task_id": str(task.id), "product": "signals", "type": "research", "run_id": run_id}}
            ),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        artefact.refresh_from_db()
        assert artefact.content == original_content
        assert str(artefact.task_id) == str(task.id)

    def test_patch_other_team_returns_404(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_report = self._create_report(team=other_team)
        artefact = SignalReportArtefact.add_log(
            team_id=other_team.id,
            report_id=str(other_report.id),
            content=NoteArtefact(note="x"),
            attribution=ArtefactAttribution.from_user(self.user.id),
        )

        response = self.client.patch(
            self._detail_url(str(other_report.id), str(artefact.id)),
            data=json.dumps({"content": {"note": "y"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    # --- DELETE (remove log artefact) ---

    def test_delete_removes_log_artefact(self):
        report = self._create_report()
        artefact = SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(report.id),
            content=CodeReference(file_path="a.py", start_line=1, end_line=1, contents="x", relevance_note="r"),
            attribution=ArtefactAttribution.from_user(self.user.id),
        )

        response = self.client.delete(self._detail_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not SignalReportArtefact.objects.filter(id=artefact.id).exists()

    @parameterized.expand([("exact", "signals"), ("padded", " signals ")])
    def test_create_task_run_cannot_assert_the_signals_product(self, _name: str, asserted_product: str):
        # `signals` is what the per-report task cap counts, so a client that could assert it
        # would fill another report's discussion allowance with its own tasks — permanently,
        # since the log is append-only. The padded case is the one a raw comparison misses:
        # content validation strips the value before it is stored, so it lands as `signals`.
        report = self._create_report()
        task = Task.objects.create(
            team=self.team, title="t", description="d", origin_product=Task.OriginProduct.SIGNAL_REPORT
        )

        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps(
                {
                    "artefact_type": "task_run",
                    "content": {"task_id": str(task.id), "product": asserted_product, "type": "discussion"},
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.TASK_RUN
        ).exists()

        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "task_run", "content": {"task_id": str(task.id)}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.TASK_RUN
        ).exists()

    def test_delete_task_run_artefact_is_rejected(self):
        # The work log is what the per-report task cap counts; a deletable log would let a
        # client at the cap free its own slots.
        report = self._create_report()
        task = Task.objects.create(
            team=self.team, title="t", description="d", origin_product=Task.OriginProduct.SIGNAL_REPORT
        )
        artefact = SignalReportArtefact.append(
            team_id=self.team.id,
            report_id=str(report.id),
            content=TaskRunArtefact(task_id=str(task.id), product="signals", type="discussion"),
            attribution=ArtefactAttribution.from_task(str(task.id)),
        )

        response = self.client.delete(self._detail_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert SignalReportArtefact.objects.filter(id=artefact.id).exists()

    @parameterized.expand(
        [
            (
                "implementation_decision",
                {"supersede": True, "reason": "the root cause moved"},
                {"supersede": False, "reason": "a client rewrote this"},
            ),
            (
                "implementation_replacement",
                {
                    "decision_id": str(uuid.UUID(int=1)),
                    "run_id": str(uuid.UUID(int=2)),
                    "decision": {"supersede": True, "reason": "the root cause moved"},
                },
                {
                    "decision_id": str(uuid.UUID(int=3)),
                    "run_id": str(uuid.UUID(int=4)),
                    "decision": {"supersede": False, "reason": "a client rewrote this"},
                },
            ),
            (
                "implementation_handover",
                {"replacement_id": str(uuid.UUID(int=1)), "status": "completed"},
                {"replacement_id": str(uuid.UUID(int=2)), "status": "failed"},
            ),
            (
                "implementation_dispatch",
                {"decision_id": str(uuid.UUID(int=1)), "status": "pending"},
                {"decision_id": str(uuid.UUID(int=2)), "status": "started"},
            ),
        ]
    )
    def test_implementation_lifecycle_artefacts_cannot_be_forged_or_removed(
        self, artefact_type: str, content: dict, edited: dict
    ) -> None:
        report = self._create_report()
        artefact = SignalReportArtefact.objects.create(
            team_id=self.team.id,
            report=report,
            type=artefact_type,
            content=json.dumps(content),
            actor_kind="system",
        )
        stored = artefact.content
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": artefact_type, "content": content}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # `edited` is valid for the type, so the refusal is what keeps the row as it was rather than
        # the payload being unusable. A rejected write must leave no trace: the status code alone
        # would still pass if a guard moved below the save.
        response = self.client.patch(
            self._detail_url(str(report.id), str(artefact.id)),
            data=json.dumps({"content": edited}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        response = self.client.delete(self._detail_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        artefact.refresh_from_db()
        assert artefact.content == stored
        assert SignalReportArtefact.objects.filter(report=report, type=artefact_type).count() == 1

    def test_delete_latest_status_artefact_reverts_canonical_to_previous(self):
        report = self._create_report()
        for priority, explanation in (("P3", "initial"), ("P1", "escalated")):
            SignalReportArtefact.append_status(
                team_id=self.team.id,
                report_id=str(report.id),
                content=PriorityAssessment(explanation=explanation, priority=Priority(priority)),
                attribution=ArtefactAttribution.system(),
            )
        latest = SignalReportArtefact.objects.filter(
            report=report, type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT
        ).order_by("-created_at")[0]

        response = self.client.delete(self._detail_url(str(report.id), str(latest.id)))
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not SignalReportArtefact.objects.filter(id=latest.id).exists()

        report_response = self.client.get(f"/api/projects/{self.team.id}/signals/reports/{report.id}/")
        assert report_response.status_code == status.HTTP_200_OK
        assert report_response.json()["priority"] == "P3"

    def test_delete_other_team_returns_404(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_report = self._create_report(team=other_team)
        artefact = SignalReportArtefact.add_log(
            team_id=other_team.id,
            report_id=str(other_report.id),
            content=NoteArtefact(note="x"),
            attribution=ArtefactAttribution.from_user(self.user.id),
        )

        response = self.client.delete(self._detail_url(str(other_report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert SignalReportArtefact.objects.filter(id=artefact.id).exists()

    def test_post_rejects_missing_artefact_type(self):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"content": []}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestSignalReportArtefactAttribution(APIBaseTest):
    """Attribution of API writes: X-PostHog-Task-Id header → task, otherwise the requesting user."""

    def _list_url(self, report_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/"

    def _create_report(self, team: Team | None = None) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team,
            status=SignalReport.Status.READY,
            title="Test report",
            summary="Test summary",
            signal_count=1,
            total_weight=1.0,
        )

    def _create_task(self, team: Team | None = None) -> Task:
        return Task.objects.create(
            team=team or self.team,
            title="task",
            description="desc",
            origin_product=Task.OriginProduct.SIGNAL_REPORT,
        )

    def _post_note(self, report: SignalReport, **extra):
        return self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "note", "content": {"note": "hello"}}),
            content_type="application/json",
            **extra,
        )

    def test_post_without_header_attributes_to_user(self):
        report = self._create_report()
        response = self._post_note(report)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        artefact = SignalReportArtefact.objects.get(id=response.json()["id"])
        assert artefact.created_by_id == self.user.id
        assert artefact.task_id is None
        assert response.json()["task_id"] is None

    def test_post_with_header_attributes_to_task(self):
        report = self._create_report()
        task = self._create_task()
        response = self._post_note(report, headers={"X-PostHog-Task-Id": str(task.id)})
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        artefact = SignalReportArtefact.objects.get(id=response.json()["id"])
        assert str(artefact.task_id) == str(task.id)
        assert artefact.created_by_id is None
        assert response.json()["task_id"] == str(task.id)

    @parameterized.expand(
        [
            ("session", False, True),
            ("session", False, False),
            ("session", True, True),
            ("deferred", False, True),
            ("failed_lookup", False, True),
            ("failed_lookup_user", False, True),
            ("sandbox_post", False, True),
            ("sandbox_put", False, True),
            ("scout_add", False, False),
            ("sandbox_scout_add", True, True),
        ]
    )
    @time_machine.travel("2026-06-15T12:00:00Z", tick=False)
    def test_reviewer_api_autostart_uses_authenticated_principal(
        self, scenario: str, writer_enabled: bool, caller_eligible: bool
    ) -> None:
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.MEMBER
        )
        _attach_github_login(self.user, "example-editor")
        colleague = User.objects.create(email="reviewer@example.com")
        OrganizationMembership.objects.create(user=colleague, organization=self.organization)
        _attach_github_login(colleague, "example-reviewer")
        SignalUserAutonomyConfig.objects.create(user=self.user, autostart_priority="P4" if caller_eligible else "P0")
        SignalUserAutonomyConfig.objects.create(user=colleague, autostart_priority="P4")
        SignalTeamConfig.objects.update_or_create(team=self.team, defaults={"autostart_enabled": True})
        Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="example-installation",
            config={"installation_id": "example-installation"},
            repository_cache=[{"id": 1, "name": "repo", "full_name": "example/repo", "private": True}],
            repository_cache_updated_at=timezone.now(),
        )
        report = self._create_report()
        task = self._create_task()
        for kind, content in (
            (
                "actionability_judgment",
                {"explanation": "A clear fix", "actionability": "immediately_actionable", "already_addressed": False},
            ),
            ("priority_judgment", {"explanation": "Affects sessions", "priority": "P1"}),
            ("repo_selection", {"repository": "example/repo", "reason": "Selected", "autostart_eligible": True}),
        ):
            SignalReportArtefact.objects.create(team=self.team, report=report, type=kind, content=json.dumps(content))
        expected_reviewers: dict[str, str | None] = {"reviewers_id": None, "corrections_id": None}
        if scenario.startswith("failed_lookup") or scenario == "sandbox_put":
            previous = SignalReportArtefact.objects.create(
                team=self.team,
                report=report,
                type="suggested_reviewers",
                content=json.dumps([{"github_login": "example-editor"}]),
                actor_kind="user",
                created_by=colleague,
                implementation_authorization={"mode": "user", "user_id": colleague.id},
            )
            SignalReportArtefact.objects.filter(id=previous.id).update(created_at=timezone.now() - timedelta(minutes=1))
            expected_reviewers["reviewers_id"] = str(previous.id)

        headers = (
            {"X-PostHog-Task-Id": str(task.id)}
            if scenario not in {"failed_lookup_user", "sandbox_post", "sandbox_put"}
            else {}
        )
        if scenario.startswith("sandbox"):
            self.client.logout()
            headers.update(self._sandbox_token_header(task=task))

        def create_task(*, team: Team, title: str, description: str, user_id: int, **kwargs: object) -> SimpleNamespace:
            implementation = Task.objects.create(team=team, title=title, created_by_id=user_id)
            run = TaskRun.objects.create(task=implementation, team=self.team)
            return SimpleNamespace(
                task_id=implementation.id, team_id=self.team.id, latest_run=SimpleNamespace(id=run.id)
            )

        with (
            patch("products.signals.backend.reviewer_rules.assignment_writer_enabled", return_value=writer_enabled),
            patch("products.signals.backend.assignment_flags.assignment_side_effects_enabled", return_value=True),
            patch("products.signals.backend.reviewer_rules.assignment_side_effects_enabled", return_value=True),
            patch(
                "products.signals.backend.auto_start.database_sync_to_async",
                side_effect=lambda f, **kw: sync_to_async(f, thread_sensitive=True),
            ),
            patch(
                "products.signals.backend.github_optional.GitHubIntegration.installation_can_access_repository",
                return_value=True,
            ),
            patch.object(tasks_facade, "create_and_run_task", side_effect=create_task),
            self.captureOnCommitCallbacks(execute=not scenario.endswith("deferred")),
        ):
            response = (self.client.put if scenario == "sandbox_put" else self.client.post)(
                f"{self._list_url(str(report.id))}{expected_reviewers['reviewers_id']}/"
                if scenario == "sandbox_put"
                else self._list_url(str(report.id)),
                {
                    "artefact_type": "suggested_reviewers",
                    "content": [{"github_login": "example-reviewer"}],
                    "expected_reviewers": expected_reviewers,
                    "reviewer_outcome": "lookup_failed" if scenario.startswith("failed_lookup") else "selected",
                    **({"reviewer_retry_reason": "Lookup unavailable"} if scenario.startswith("failed_lookup") else {}),
                    "implementation_authorization": {"mode": "reviewer"},
                },
                format="json",
                headers=headers,
            )

            if scenario.endswith("scout_add"):
                SignalReportArtefact.objects.filter(id=response.json()["id"]).update(
                    created_at=timezone.now() - timedelta(seconds=1)
                )
                assert add_scout_report_reviewers(
                    team_id=self.team.id,
                    report_id=str(report.id),
                    additions=[SuggestedReviewerEntry(github_login="example-editor")],
                    max_reviewers=2,
                    attribution=ArtefactAttribution.system(),
                )

            if scenario.endswith(("deferred", "scout_add")):
                from products.signals.backend.auto_start import maybe_autostart_from_report_artefacts

                async_to_sync(maybe_autostart_from_report_artefacts)(team_id=self.team.id, report_id=str(report.id))

        assert response.status_code == (status.HTTP_200_OK if scenario == "sandbox_put" else status.HTTP_201_CREATED), (
            response.json()
        )
        assert list(
            Task.objects.filter(team=self.team).exclude(id=task.id).values_list("created_by_id", flat=True)
        ) == ([self.user.id] if caller_eligible and not scenario.startswith("sandbox") else [])

    def _sandbox_token_header(self, *, task: Task | None = None) -> dict[str, str]:
        application = OAuthApplication.objects.create(
            name="Sandbox app",
            client_id=SIGNALS_APP_CLIENT_ID_DEV,
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_sandbox_note_mention_token",
            expires=timezone.now() + timedelta(hours=1),
            scope="inbox:write task:write",
            sandbox_task_id=(task or self._create_task()).id,
        )
        return {"Authorization": f"Bearer {token.token}"}

    @parameterized.expand(
        [("person", "none", [[5]]), ("task_header", "task_header", []), ("sandbox_token", "sandbox_token", [])]
    )
    def test_post_note_pings_mentions_only_for_a_person(self, _name, credential, expected_user_ids):
        report = self._create_report()
        headers: dict[str, str] = {}
        if credential == "task_header":
            headers = {"X-PostHog-Task-Id": str(self._create_task().id)}
        elif credential == "sandbox_token":
            self.client.logout()
            headers = self._sandbox_token_header()
        with (
            patch(
                "products.signals.backend.report_note_mentions.send_report_note_mention_notifications.delay"
            ) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                self._list_url(str(report.id)),
                data=json.dumps({"artefact_type": "note", "content": {"note": "@member:5 can you look"}}),
                content_type="application/json",
                headers=headers,
            )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert [call.kwargs["user_ids"] for call in delay.call_args_list] == expected_user_ids

    def test_patch_note_with_a_bad_task_header_saves_nothing(self):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "note", "content": {"note": "first"}}),
            content_type="application/json",
        )
        artefact_id = response.json()["id"]

        response = self.client.patch(
            f"{self._list_url(str(report.id))}{artefact_id}/",
            data=json.dumps({"content": {"note": "second"}}),
            content_type="application/json",
            headers={"X-PostHog-Task-Id": "not-a-uuid"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert json.loads(SignalReportArtefact.objects.get(id=artefact_id).content)["note"] == "first"

    def test_patch_note_pings_only_the_mentions_it_adds(self):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "note", "content": {"note": "@member:5 look"}}),
            content_type="application/json",
        )
        artefact_id = response.json()["id"]
        with (
            patch(
                "products.signals.backend.report_note_mentions.send_report_note_mention_notifications.delay"
            ) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"{self._list_url(str(report.id))}{artefact_id}/",
                data=json.dumps({"content": {"note": "@member:5 and @member:6 look"}}),
                content_type="application/json",
            )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [call.kwargs["user_ids"] for call in delay.call_args_list] == [[6]]

    def test_post_with_foreign_team_task_header_returns_400(self):
        report = self._create_report()
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        foreign_task = self._create_task(team=other_team)
        response = self._post_note(report, headers={"X-PostHog-Task-Id": str(foreign_task.id)})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SignalReportArtefact.objects.filter(report=report).exists()

    @parameterized.expand([("not-a-uuid",), ("0000",)])
    def test_post_with_malformed_task_header_returns_400(self, header_value):
        report = self._create_report()
        response = self._post_note(report, headers={"X-PostHog-Task-Id": header_value})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_post_with_unknown_task_header_returns_400(self):
        report = self._create_report()
        response = self._post_note(report, headers={"X-PostHog-Task-Id": str(uuid.uuid4())})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_exposes_created_by_and_task_id(self):
        report = self._create_report()
        assert self._post_note(report).status_code == status.HTTP_201_CREATED
        task = self._create_task()
        assert (
            self._post_note(report, headers={"X-PostHog-Task-Id": str(task.id)}).status_code == status.HTTP_201_CREATED
        )

        response = self.client.get(self._list_url(str(report.id)))
        assert response.status_code == status.HTTP_200_OK
        by_task = {row["task_id"]: row for row in response.json()["results"]}
        user_row = by_task[None]
        task_row = by_task[str(task.id)]
        assert user_row["created_by"]["id"] == self.user.id
        assert task_row["created_by"] is None

    def test_dismissal_via_state_action_is_attributed(self):
        report = self._create_report()
        response = self.client.post(
            f"/api/projects/{self.team.id}/signals/reports/{report.id}/state/",
            data=json.dumps({"state": "suppressed", "dismissal_reason": "analysis_wrong"}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        dismissal = SignalReportArtefact.objects.get(report=report, type=SignalReportArtefact.ArtefactType.DISMISSAL)
        assert dismissal.created_by_id == self.user.id

    def test_post_rejects_content_not_matching_type_schema(self):
        report = self._create_report()
        response = self.client.post(
            self._list_url(str(report.id)),
            data=json.dumps({"artefact_type": "commit", "content": {"repository": "a/b"}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_patch_rejects_content_not_matching_type_schema(self):
        report = self._create_report()
        artefact = SignalReportArtefact.add_log(
            team_id=self.team.id,
            report_id=str(report.id),
            content=NoteArtefact(note="before"),
            attribution=ArtefactAttribution.from_user(self.user.id),
        )
        response = self.client.patch(
            f"{self._list_url(str(report.id))}{artefact.id}/",
            data=json.dumps({"content": {"note": "   "}}),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        artefact.refresh_from_db()
        assert json.loads(artefact.content) == {"note": "before", "author": None}


_COMMIT_CONTENT = {
    "repository": "PostHog/posthog",
    "branch": "posthog-code/fix-foo",
    "commit_sha": "abc123f",
    "message": "fix: foo",
}


class TestSignalReportCommitDiff(APIBaseTest):
    """The commit artefact `diff` action — status-code contract the UI relies on."""

    def _diff_url(self, report_id: str, artefact_id: str) -> str:
        return f"/api/projects/{self.team.id}/signals/reports/{report_id}/artefacts/{artefact_id}/diff/"

    def _create_report(self) -> SignalReport:
        return SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.READY,
            title="Test report",
            summary="Test summary",
            signal_count=1,
            total_weight=1.0,
        )

    def _create_commit_artefact(
        self, report: SignalReport, content: dict | list | None = None, task: Task | None = None
    ) -> SignalReportArtefact:
        return SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.COMMIT,
            content=json.dumps(content if content is not None else _COMMIT_CONTENT),
            task=task,
            actor_kind=SignalActorKind.TASK if task else None,
        )

    def test_diff_rejects_non_commit_artefact(self):
        report = self._create_report()
        artefact = SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.NOTE,
            content=json.dumps({"note": "x"}),
        )
        response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "commit artefacts" in response.json()["error"]

    @parameterized.expand(
        [
            ("missing_repository", {"branch": "b", "commit_sha": "abc123f", "message": "m"}),
            ("missing_branch", {"repository": "PostHog/posthog", "commit_sha": "abc123f", "message": "m"}),
        ]
    )
    def test_diff_rejects_incomplete_content(self, _name, content):
        report = self._create_report()
        artefact = self._create_commit_artefact(report, content)
        response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("no_integration", {"return_value": None}, status.HTTP_404_NOT_FOUND, "github_repository_inaccessible"),
            (
                "installation_unavailable",
                {"side_effect": GitHubInstallationUnavailableError("token refresh after 401 failed")},
                status.HTTP_403_FORBIDDEN,
                "github_installation_unavailable",
            ),
        ]
    )
    def test_diff_links_github_settings_when_github_cannot_serve_repo(
        self, _name: str, lookup: dict, expected_status: int, expected_code: str
    ) -> None:
        report = self._create_report()
        artefact = self._create_commit_artefact(report)
        with patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository", **lookup):
            response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))
        assert response.status_code == expected_status
        assert response.json()["code"] == expected_code
        assert response.json()["remediation_url"] == f"/project/{self.team.id}/settings/project-integrations"

    def _mock_github(self, result: dict):
        github = patch("products.signals.backend.views.GitHubIntegration.first_for_team_repository").start()
        self.addCleanup(patch.stopall)
        github.return_value.get_default_branch.return_value = "master"
        github.return_value.get_diff.return_value = result
        return github

    def test_diff_success_returns_diff_and_truncated(self):
        report = self._create_report()
        artefact = self._create_commit_artefact(report)
        self._mock_github({"success": True, "diff": "diff --git a b", "truncated": False})

        response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"diff": "diff --git a b", "truncated": False}

    def test_diff_uses_linked_pr_after_its_branch_is_deleted(self):
        report = self._create_report()
        task = Task.objects.create(team=self.team, title="Implementation", description="", origin_product="signals")
        artefact = self._create_commit_artefact(report, task=task)
        pull_request = SignalReportPullRequest.objects.create(
            team=self.team,
            repository="PostHog/posthog",
            number=42,
            url="https://github.com/PostHog/posthog/pull/42",
            state=SignalReportPullRequest.State.MERGED,
        )
        SignalReportArtefact.objects.create(
            team=self.team,
            report=report,
            type=SignalReportArtefact.ArtefactType.PULL_REQUEST,
            content=json.dumps({"url": pull_request.url}),
            task=task,
            actor_kind=SignalActorKind.TASK,
            pull_request=pull_request,
        )
        github = self._mock_github({"success": False, "error": "Not Found", "status_code": 404})
        github.return_value.get_pull_request_diff.return_value = {
            "success": True,
            "diff": "diff --git durable-pr",
            "truncated": False,
        }

        response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"diff": "diff --git durable-pr", "truncated": False}
        github.return_value.get_pull_request_diff.assert_called_once_with("PostHog/posthog", 42)
        github.return_value.get_diff.assert_not_called()

    def test_diff_uses_unique_pr_when_deduplication_keeps_another_task(self):
        report = self._create_report()
        task = Task.objects.create(team=self.team, title="Implementation", description="", origin_product="signals")
        other_task = Task.objects.create(
            team=self.team, title="Earlier implementation", description="", origin_product="signals"
        )
        artefact = self._create_commit_artefact(report, task=task)
        github = self._mock_github({"success": False, "error": "Not Found", "status_code": 404})
        github.return_value.get_pull_request_diff.return_value = {
            "success": True,
            "diff": "diff --git durable-pr",
            "truncated": False,
        }
        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={
                str(report.id): [
                    ImplementationPr(
                        url="https://github.com/PostHog/posthog/pull/42",
                        merged=True,
                        task_id=str(other_task.id),
                    )
                ]
            },
        ):
            response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))

        assert response.status_code == status.HTTP_200_OK
        github.return_value.get_pull_request_diff.assert_called_once_with("PostHog/posthog", 42)
        github.return_value.get_pull_request.assert_not_called()
        github.return_value.get_diff.assert_not_called()

    def test_diff_disambiguates_stacked_prs_by_branch(self):
        report = self._create_report()
        artefact = self._create_commit_artefact(report)
        github = self._mock_github({"success": False, "error": "Not Found", "status_code": 404})
        github.return_value.get_pull_request.side_effect = [
            {"success": True, "head_branch": "posthog-code/other"},
            {"success": True, "head_branch": _COMMIT_CONTENT["branch"]},
        ]
        github.return_value.get_pull_request_diff.return_value = {
            "success": True,
            "diff": "diff --git stacked-pr",
            "truncated": False,
        }
        with patch(
            "products.signals.backend.views.fetch_implementation_prs_for_reports",
            return_value={
                str(report.id): [
                    ImplementationPr(url="https://github.com/PostHog/posthog/pull/41", merged=False),
                    ImplementationPr(url="https://github.com/PostHog/posthog/pull/42", merged=True),
                ]
            },
        ):
            response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))

        assert response.status_code == status.HTTP_200_OK
        github.return_value.get_pull_request_diff.assert_called_once_with("PostHog/posthog", 42)
        github.return_value.get_diff.assert_not_called()

    def test_diff_maps_upstream_404(self):
        report = self._create_report()
        artefact = self._create_commit_artefact(report)
        self._mock_github({"success": False, "error": "Not Found", "status_code": 404})

        response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_diff_maps_upstream_failure_to_502(self):
        report = self._create_report()
        artefact = self._create_commit_artefact(report)
        self._mock_github({"success": False, "error": "boom", "status_code": 500})

        response = self.client.get(self._diff_url(str(report.id), str(artefact.id)))
        assert response.status_code == status.HTTP_502_BAD_GATEWAY
