import json
from typing import Any

import pytest
from unittest.mock import patch

from django.apps import apps
from django.core.cache import cache

from rest_framework.test import APIClient

from posthog.models import Organization, Team, User
from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership
from posthog.models.user_integration import UserIntegration

from products.signals.backend.artefact_schemas import PullRequestLink
from products.signals.backend.implementation_pr import ImplementationPr
from products.signals.backend.models import (
    ArtefactAttribution,
    AutonomyPriority,
    SignalReport,
    SignalReportArtefact,
    SignalReportPullRequest,
    SignalReportSlackThread,
    SignalReportTask,
    SignalTeamConfig,
    SignalUserAutonomyConfig,
)
from products.signals.backend.personal_slack_notifications import (
    PersonalSlackCardInput,
    build_personal_slack_card,
    dispatch_personal_slack_notifications,
    resolve_personal_card_status,
    sync_personal_slack_report_cards,
)
from products.signals.backend.pull_requests import update_pull_request_review_decision, update_pull_request_state
from products.signals.backend.report_generation.research import ActionabilityChoice
from products.signals.backend.slack_inbox_notifications import (
    dispatch_inbox_item_notifications,
    dispatch_reviewer_added_notifications,
)
from products.signals.backend.slack_report_threads import dispatch_implementation_pr_notifications


@pytest.mark.parametrize(
    ("report_status", "prs", "expected_key", "expected_terminal"),
    [
        (SignalReport.Status.READY, (), "needs_review", False),
        (
            SignalReport.Status.READY,
            (ImplementationPr(url="https://github.com/posthog/posthog/pull/1", merged=False, state="draft"),),
            "draft_pr",
            False,
        ),
        (
            SignalReport.Status.READY,
            (ImplementationPr(url="https://github.com/posthog/posthog/pull/1", merged=False, state="open"),),
            "pr_ready",
            False,
        ),
        (
            SignalReport.Status.READY,
            (
                ImplementationPr(
                    url="https://github.com/posthog/posthog/pull/1",
                    merged=False,
                    state="open",
                    review_decision=SignalReportPullRequest.ReviewDecision.APPROVED,
                ),
            ),
            "pr_approved",
            False,
        ),
        (
            SignalReport.Status.READY,
            (
                ImplementationPr(
                    url="https://github.com/posthog/posthog/pull/1",
                    merged=False,
                    state="open",
                    review_decision=SignalReportPullRequest.ReviewDecision.CHANGES_REQUESTED,
                ),
            ),
            "changes_requested",
            False,
        ),
        (
            SignalReport.Status.READY,
            (ImplementationPr(url="https://github.com/posthog/posthog/pull/1", merged=True, state="merged"),),
            "pr_merged",
            True,
        ),
        (
            SignalReport.Status.READY,
            (ImplementationPr(url="https://github.com/posthog/posthog/pull/1", merged=False, state="closed"),),
            "pr_closed",
            True,
        ),
        (SignalReport.Status.RESOLVED, (), "resolved", True),
        (SignalReport.Status.SUPPRESSED, (), "dismissed", True),
        (SignalReport.Status.CLOSED, (), "closed", True),
    ],
)
def test_resolve_personal_card_status(
    report_status: str,
    prs: tuple[ImplementationPr, ...],
    expected_key: str,
    expected_terminal: bool,
) -> None:
    status = resolve_personal_card_status(report_status, prs)
    assert status.key == expected_key
    assert status.is_terminal is expected_terminal


def test_build_personal_slack_card_switches_cta_and_strips_actions_when_terminal() -> None:
    active_no_pr = build_personal_slack_card(
        PersonalSlackCardInput(
            report_id="report-1",
            team_id=42,
            title="fix(billing): Duplicate invoices",
            summary="Duplicate invoices fired for 10 customers.\n\n## Impact\n\nDouble charges on renewal.",
            report_status=SignalReport.Status.READY,
            priority=AutonomyPriority.P1,
            pull_requests=(),
            offer_implementation=True,
            slack_integration_id=7,
        )
    )
    active_blocks = active_no_pr.attachments[0]["blocks"]
    action_blocks = [b for b in active_blocks if b["type"] == "actions"]
    assert len(action_blocks) == 1
    labels = [el["text"]["text"] for el in action_blocks[0]["elements"]]
    assert labels == ["Implement", "Review in PostHog", "Mark resolved", "Dismiss", "Remove me"]
    assert active_no_pr.status_key == "needs_review"

    active_with_pr = build_personal_slack_card(
        PersonalSlackCardInput(
            report_id="report-1",
            team_id=42,
            title="fix(billing): Duplicate invoices",
            summary="Duplicate invoices fired for 10 customers.",
            report_status=SignalReport.Status.READY,
            priority=AutonomyPriority.P1,
            pull_requests=(
                ImplementationPr(
                    url="https://github.com/posthog/posthog/pull/99",
                    merged=False,
                    state="open",
                ),
            ),
            offer_implementation=False,
            slack_integration_id=7,
        )
    )
    pr_action_blocks = [b for b in active_with_pr.attachments[0]["blocks"] if b["type"] == "actions"]
    pr_labels = [el["text"]["text"] for el in pr_action_blocks[0]["elements"]]
    assert pr_labels == ["Review PR", "Review in PostHog", "Mark resolved", "Dismiss", "Remove me"]
    assert pr_action_blocks[0]["elements"][0]["url"] == "https://github.com/posthog/posthog/pull/99"
    assert active_with_pr.status_key == "pr_ready"

    merged_card = build_personal_slack_card(
        PersonalSlackCardInput(
            report_id="report-1",
            team_id=42,
            title="fix(billing): Duplicate invoices",
            summary="Duplicate invoices fired for 10 customers.",
            report_status=SignalReport.Status.READY,
            priority=AutonomyPriority.P1,
            pull_requests=(
                ImplementationPr(
                    url="https://github.com/posthog/posthog/pull/99",
                    merged=True,
                    state="merged",
                ),
            ),
            offer_implementation=False,
            slack_integration_id=7,
        )
    )
    merged_action_blocks = [b for b in merged_card.attachments[0]["blocks"] if b["type"] == "actions"]
    merged_labels = [el["text"]["text"] for el in merged_action_blocks[0]["elements"]]
    assert merged_labels == ["View PR", "Open in PostHog"]
    assert merged_card.status_key == "pr_merged"


def _create_ready_report_with_reviewer(team: Team, reviewer: User) -> SignalReport:
    report = SignalReport.objects.create(
        team=team,
        status=SignalReport.Status.READY,
        title="fix(checkout): Checkout errors spiked",
        summary="Checkout failed after deploy.",
    )
    SignalReportArtefact.objects.create(
        team=team,
        report=report,
        type=SignalReportArtefact.ArtefactType.ACTIONABILITY_JUDGMENT,
        content=json.dumps({"actionability": ActionabilityChoice.IMMEDIATELY_ACTIONABLE.value}),
    )
    SignalReportArtefact.objects.create(
        team=team,
        report=report,
        type=SignalReportArtefact.ArtefactType.PRIORITY_JUDGMENT,
        content=json.dumps({"priority": AutonomyPriority.P1}),
    )
    SignalReportArtefact.objects.create(
        team=team,
        report=report,
        type=SignalReportArtefact.ArtefactType.SUGGESTED_REVIEWERS,
        content=json.dumps([{"user_uuid": str(reviewer.uuid), "reason": "code owner"}]),
    )
    return report


class _FakeSlackClient:
    def __init__(self, *, email_found: bool = True) -> None:
        self.email_found = email_found
        self.retry_handlers: list[Any] = []
        self.posted: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self.posted.append(kwargs)
        return {"ok": True, "ts": "1700000000.000100", "channel": "D999999"}

    def chat_update(self, **kwargs: Any) -> dict[str, Any]:
        self.updated.append(kwargs)
        return {"ok": True}

    def users_info(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "user": {
                "id": "U123456",
                "team_id": "T123",
                "name": "sam",
                "deleted": False,
                "is_bot": False,
                "is_restricted": False,
                "is_ultra_restricted": False,
                "profile": {"display_name": "Sam"},
            },
        }

    def users_lookupByEmail(self, **kwargs: Any) -> dict[str, Any]:
        if not self.email_found:
            return {"ok": False, "error": "users_not_found"}
        return {"ok": True, "user": {"id": "U123456"}}


@pytest.mark.django_db
def test_dispatch_personal_dm_runs_independently_and_updates_in_place_on_repeat() -> None:
    org = Organization.objects.create(name="Test Org")
    team = Team.objects.create(organization=org, name="Test Team")
    user = User.objects.create_and_join(org, "sam@example.com", "password123")
    Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    UserIntegration.objects.create(
        user=user,
        kind=UserIntegration.IntegrationKind.SLACK,
        integration_id="U123456",
        config={"slack_team_id": "T123"},
    )
    SignalUserAutonomyConfig.objects.create(user=user, personal_slack_bot_notifications_enabled=True)
    report = _create_ready_report_with_reviewer(team, user)

    fake_client = _FakeSlackClient()
    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=True,
        ),
        patch("products.signals.backend.personal_slack_notifications.ph_scoped_capture"),
    ):
        assert dispatch_inbox_item_notifications(str(report.id), team.id) == 0
        sent = dispatch_personal_slack_notifications(report_id=str(report.id), team_id=team.id)
        assert sent == 1
        assert len(fake_client.posted) == 1
        post_kwargs = fake_client.posted[0]
        assert post_kwargs["channel"] == "U123456"
        assert "attachments" in post_kwargs
        assert "blocks" not in post_kwargs

        thread = SignalReportSlackThread.objects.for_team(team.id).get(
            report_id=report.id,
            kind=SignalReportSlackThread.Kind.PERSONAL_DM,
        )
        assert thread.channel == "D999999"
        assert thread.thread_ts == "1700000000.000100"
        assert thread.target == "U123456"
        assert thread.recipient_user_ids == [user.id]

        # Re-dispatch updates the existing DM card in place instead of posting a second DM.
        sent_again = dispatch_personal_slack_notifications(report_id=str(report.id), team_id=team.id)
        assert sent_again == 1
        assert len(fake_client.posted) == 1
        assert len(fake_client.updated) == 1
        assert fake_client.updated[0]["channel"] == "D999999"
        assert fake_client.updated[0]["ts"] == "1700000000.000100"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("setting_enabled", "flag_enabled", "has_slack_mapping", "expected_sent"),
    [
        (False, True, True, 0),
        (True, False, True, 0),
        (True, True, False, 0),
        (True, True, True, 1),
    ],
)
def test_dispatch_personal_dm_enforces_opt_in_flag_and_mapping(
    setting_enabled: bool,
    flag_enabled: bool,
    has_slack_mapping: bool,
    expected_sent: int,
) -> None:
    cache.clear()
    org = Organization.objects.create(name="Gate Org")
    team = Team.objects.create(organization=org, name="Gate Team")
    user = User.objects.create_and_join(org, "alex@example.com", "password123")
    Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    SignalUserAutonomyConfig.objects.create(
        user=user,
        personal_slack_bot_notifications_enabled=setting_enabled,
    )
    report = _create_ready_report_with_reviewer(team, user)

    fake_client = _FakeSlackClient(email_found=has_slack_mapping)

    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=flag_enabled,
        ),
        patch("products.signals.backend.personal_slack_notifications.ph_scoped_capture"),
    ):
        sent = dispatch_personal_slack_notifications(report_id=str(report.id), team_id=team.id)
        assert sent == expected_sent
        assert len(fake_client.posted) == expected_sent


@pytest.mark.django_db
def test_pr_opened_and_state_changes_update_personal_dm_in_place_without_thread_replies(
    django_capture_on_commit_callbacks,
) -> None:
    org = Organization.objects.create(name="PR Org")
    team = Team.objects.create(organization=org, name="PR Team")
    user = User.objects.create_and_join(org, "sam@example.com", "password123")
    integration = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    SignalTeamConfig.objects.create(
        team=team,
        default_slack_notification_channel="C111111|#inbox",
        default_slack_notification_integration_id=integration.id,
    )
    report = _create_ready_report_with_reviewer(team, user)
    task_model = apps.get_model("tasks", "Task")
    task = task_model.objects.create(team=team, title="Fix checkout", repository="posthog/posthog")
    SignalReportTask.objects.create(
        team=team,
        report=report,
        task=task,
        relationship="implementation",
    )
    pr = SignalReportPullRequest.objects.for_team(team.id).create(
        team=team,
        repository="posthog/posthog",
        number=42,
        url="https://github.com/posthog/posthog/pull/42",
        state=SignalReportPullRequest.State.OPEN,
    )
    SignalReportArtefact.objects.create(
        team=team,
        report=report,
        type=SignalReportArtefact.ArtefactType.PULL_REQUEST,
        content=PullRequestLink(url=pr.url).model_dump_json(),
        pull_request=pr,
        task_id=task.id,
        actor_kind=ArtefactAttribution.from_task(str(task.id)).kind,
    )
    SignalReportSlackThread.objects.for_team(team.id).create(
        team=team,
        report=report,
        integration=integration,
        slack_workspace_id="T123",
        channel="D999999",
        thread_ts="1700000000.000100",
        kind=SignalReportSlackThread.Kind.PERSONAL_DM,
        target="U123456",
        recipient_user_ids=[user.id],
    )

    fake_client = _FakeSlackClient()
    with patch("posthog.models.integration.slack.WebClient", return_value=fake_client):
        updated = dispatch_implementation_pr_notifications(
            team_id=team.id,
            task_id=str(task.id),
            pr_url=pr.url,
        )
        assert updated == 1
        assert fake_client.posted == []
        assert len(fake_client.updated) == 1
        update_kwargs = fake_client.updated[0]
        assert update_kwargs["channel"] == "D999999"
        assert update_kwargs["ts"] == "1700000000.000100"
        assert update_kwargs["blocks"] == []
        assert "PR ready for review" in update_kwargs["text"]

        scheduled_syncs: list[tuple[int, str]] = []
        with (
            patch(
                "products.signals.backend.tasks.sync_personal_slack_report_cards_task.delay",
                side_effect=lambda *, team_id, report_id: scheduled_syncs.append((team_id, report_id)),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            update_pull_request_review_decision(
                team_id=team.id,
                repository="posthog/posthog",
                number=42,
                review_decision=SignalReportPullRequest.ReviewDecision.APPROVED,
            )
            update_pull_request_state(
                team_id=team.id,
                repository="posthog/posthog",
                number=42,
                state=SignalReportPullRequest.State.MERGED,
            )
        assert (team.id, str(report.id)) in scheduled_syncs

        fake_client.updated.clear()
        assert sync_personal_slack_report_cards(team_id=team.id, report_id=str(report.id)) == 1
        merged_kwargs = fake_client.updated[0]
        assert "PR merged" in merged_kwargs["text"] or "Resolved" in merged_kwargs["text"]


@pytest.mark.django_db
def test_sync_skips_personal_dm_when_recipient_loses_org_membership() -> None:
    org = Organization.objects.create(name="Revoke Org")
    team = Team.objects.create(organization=org, name="Revoke Team")
    user = User.objects.create_and_join(org, "former@example.com", "password123")
    integration = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    report = _create_ready_report_with_reviewer(team, user)
    SignalReportSlackThread.objects.for_team(team.id).create(
        team=team,
        report=report,
        integration=integration,
        slack_workspace_id="T123",
        channel="D999999",
        thread_ts="1700000000.000100",
        kind=SignalReportSlackThread.Kind.PERSONAL_DM,
        target="U123456",
        recipient_user_ids=[user.id],
    )
    OrganizationMembership.objects.filter(user=user, organization=org).delete()

    fake_client = _FakeSlackClient()
    with patch("posthog.models.integration.slack.WebClient", return_value=fake_client):
        assert sync_personal_slack_report_cards(team_id=team.id, report_id=str(report.id)) == 0
        assert fake_client.updated == []


@pytest.mark.django_db
def test_reviewer_added_dispatches_personal_dm_without_legacy_channel() -> None:
    org = Organization.objects.create(name="Added Org")
    team = Team.objects.create(organization=org, name="Added Team")
    user = User.objects.create_and_join(org, "added@example.com", "password123")
    Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    UserIntegration.objects.create(
        user=user,
        kind=UserIntegration.IntegrationKind.SLACK,
        integration_id="U123456",
        config={"slack_team_id": "T123"},
    )
    SignalUserAutonomyConfig.objects.create(user=user, personal_slack_bot_notifications_enabled=True)
    report = _create_ready_report_with_reviewer(team, user)

    fake_client = _FakeSlackClient()
    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=True,
        ),
        patch("products.signals.backend.personal_slack_notifications.ph_scoped_capture"),
    ):
        sent = dispatch_reviewer_added_notifications(
            report_id=str(report.id),
            team_id=team.id,
            added_github_logins=[],
            added_user_uuids=[str(user.uuid)],
        )
        assert sent == 1
        assert len(fake_client.posted) == 1


@pytest.mark.django_db
def test_signal_autonomy_api_toggles_personal_slack_bot_notifications_independently() -> None:
    org = Organization.objects.create(name="API Org")
    team = Team.objects.create(organization=org, name="API Team")
    user = User.objects.create_and_join(org, "api@example.com", "password123")
    integration = Integration.objects.create(team=team, kind="slack", integration_id="T123")
    SignalUserAutonomyConfig.objects.create(
        user=user,
        autostart_priority=AutonomyPriority.P1,
        slack_notification_integration=integration,
        slack_notification_channel="C0123ABC456|#alerts",
    )

    client = APIClient()
    client.force_authenticate(user=user)

    enable_response = client.post(
        "/api/users/@me/signal_autonomy/",
        {"personal_slack_bot_notifications_enabled": True},
        format="json",
    )
    assert enable_response.status_code == 200
    assert enable_response.json()["personal_slack_bot_notifications_enabled"] is True
    assert enable_response.json()["slack_notification_channel"] == "C0123ABC456|#alerts"
    assert enable_response.json()["autostart_priority"] == AutonomyPriority.P1

    get_response = client.get("/api/users/@me/signal_autonomy/")
    assert get_response.status_code == 200
    assert get_response.json()["personal_slack_bot_notifications_enabled"] is True
