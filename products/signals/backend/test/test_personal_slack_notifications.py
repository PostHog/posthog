import json
from typing import Any

import pytest
from unittest.mock import patch

from django.apps import apps

from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from posthog.models import Organization, Team, User
from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership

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
    PersonalSlackCardSyncRetry,
    build_personal_slack_card,
    resolve_personal_card_status,
    retire_personal_slack_cards_for_user,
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
    def __init__(self) -> None:
        self.retry_handlers: list[Any] = []
        self.posted: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self.posted.append(kwargs)
        channel = "D999999" if str(kwargs.get("channel", "")).startswith("U") else kwargs.get("channel", "C111111")
        return {"ok": True, "ts": f"1700000000.000{len(self.posted):03d}", "channel": channel}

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
        return {"ok": True, "user": {"id": "U123456"}}


@pytest.mark.django_db
def test_flagged_direct_message_renders_living_card_leaving_team_channel_untouched() -> None:
    org = Organization.objects.create(name="Test Org")
    team = Team.objects.create(organization=org, name="Test Team")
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
    SignalUserAutonomyConfig.objects.create(
        user=user,
        slack_notification_integration=integration,
        slack_notification_channel="U123456|@sam",
    )
    report = _create_ready_report_with_reviewer(team, user)

    fake_client = _FakeSlackClient()
    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=True,
        ),
        patch(
            "products.signals.backend.slack_inbox_notifications.organization_inbox_slack_state_buttons_enabled",
            return_value=True,
        ),
        patch("products.signals.backend.slack_inbox_notifications.ph_scoped_capture"),
    ):
        sent = dispatch_inbox_item_notifications(str(report.id), team.id)
        assert sent == 2

        dm_posts = [p for p in fake_client.posted if p["channel"] == "U123456"]
        dm_replies = [p for p in fake_client.posted if p["channel"] == "D999999"]
        channel_posts = [p for p in fake_client.posted if p["channel"] == "C111111" and "thread_ts" not in p]
        channel_replies = [p for p in fake_client.posted if p["channel"] == "C111111" and "thread_ts" in p]

        assert len(dm_posts) == 1
        assert "attachments" in dm_posts[0]
        assert "blocks" not in dm_posts[0]
        # Personal living card carries state buttons inline, so no DM thread reply is posted.
        assert dm_replies == []

        # Team channel keeps the standard block message and follow-up state buttons reply.
        assert len(channel_posts) == 1
        assert "blocks" in channel_posts[0]
        assert "attachments" not in channel_posts[0]
        assert len(channel_replies) == 1

        thread = SignalReportSlackThread.objects.for_team(team.id).get(
            report_id=report.id,
            kind=SignalReportSlackThread.Kind.PERSONAL_DM,
        )
        assert thread.channel == "D999999"
        assert thread.target == "U123456"
        assert thread.recipient_user_ids == [user.id]

        # Re-dispatching updates the DM card in place instead of posting a second DM.
        dm_posts_before = len(dm_posts)
        dispatch_inbox_item_notifications(str(report.id), team.id)
        assert len([p for p in fake_client.posted if p["channel"] == "U123456"]) == dm_posts_before
        assert len(fake_client.updated) == 1
        assert fake_client.updated[0]["channel"] == "D999999"
        assert fake_client.updated[0]["ts"] == thread.thread_ts


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("target", "flag_enabled", "expect_living_card"),
    [
        ("U123456|@sam", False, False),
        ("C222222|#my-alerts", True, False),
        ("U123456|@sam", True, True),
    ],
)
def test_personal_card_applies_only_to_flagged_direct_messages(
    target: str,
    flag_enabled: bool,
    expect_living_card: bool,
) -> None:
    org = Organization.objects.create(name="Gate Org")
    team = Team.objects.create(organization=org, name="Gate Team")
    user = User.objects.create_and_join(org, "alex@example.com", "password123")
    integration = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    SignalUserAutonomyConfig.objects.create(
        user=user,
        slack_notification_integration=integration,
        slack_notification_channel=target,
    )
    report = _create_ready_report_with_reviewer(team, user)

    fake_client = _FakeSlackClient()
    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=flag_enabled,
        ),
        patch(
            "products.signals.backend.slack_inbox_notifications.organization_inbox_slack_state_buttons_enabled",
            return_value=False,
        ),
        patch("products.signals.backend.slack_inbox_notifications.ph_scoped_capture"),
    ):
        sent = dispatch_inbox_item_notifications(str(report.id), team.id)
        assert sent == 1
        assert len(fake_client.posted) == 1
        post = fake_client.posted[0]
        assert ("attachments" in post) is expect_living_card
        assert ("blocks" in post) is (not expect_living_card)
        expected_kind = (
            SignalReportSlackThread.Kind.PERSONAL_DM
            if expect_living_card
            else SignalReportSlackThread.Kind.INBOX_NOTIFICATION
        )
        assert SignalReportSlackThread.objects.for_team(team.id).filter(report=report, kind=expected_kind).exists()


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
    SignalUserAutonomyConfig.objects.create(
        user=user,
        slack_notification_integration=integration,
        slack_notification_channel="U123456|@sam",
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
    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=True,
        ),
    ):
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
        with patch(
            "products.signals.backend.tasks.sync_personal_slack_report_cards_task.delay",
            side_effect=lambda *, team_id, report_id: scheduled_syncs.append((team_id, report_id)),
        ):
            with django_capture_on_commit_callbacks(execute=True):
                update_pull_request_review_decision(
                    team_id=team.id,
                    repository="posthog/posthog",
                    number=42,
                    review_decision=SignalReportPullRequest.ReviewDecision.APPROVED,
                )
            assert len(scheduled_syncs) == 1
            # Repeating an unchanged review decision does not schedule a redundant Slack update.
            with django_capture_on_commit_callbacks(execute=True):
                update_pull_request_review_decision(
                    team_id=team.id,
                    repository="posthog/posthog",
                    number=42,
                    review_decision=SignalReportPullRequest.ReviewDecision.APPROVED,
                )
            assert len(scheduled_syncs) == 1
            with django_capture_on_commit_callbacks(execute=True):
                update_pull_request_state(
                    team_id=team.id,
                    repository="posthog/posthog",
                    number=42,
                    state=SignalReportPullRequest.State.MERGED,
                )
        assert (team.id, str(report.id)) in scheduled_syncs
        assert len(scheduled_syncs) >= 2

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
def test_reviewer_added_sends_living_card_for_flagged_dm_user() -> None:
    org = Organization.objects.create(name="Added Org")
    team = Team.objects.create(organization=org, name="Added Team")
    user = User.objects.create_and_join(org, "added@example.com", "password123")
    integration = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    SignalUserAutonomyConfig.objects.create(
        user=user,
        slack_notification_integration=integration,
        slack_notification_channel="U123456|@sam",
    )
    report = _create_ready_report_with_reviewer(team, user)

    fake_client = _FakeSlackClient()
    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=True,
        ),
        patch("products.signals.backend.slack_inbox_notifications.ph_scoped_capture"),
    ):
        sent = dispatch_reviewer_added_notifications(
            report_id=str(report.id),
            team_id=team.id,
            added_github_logins=[],
            added_user_uuids=[str(user.uuid)],
        )
        assert sent == 1
        assert len(fake_client.posted) == 1
        assert "attachments" in fake_client.posted[0]
        assert "blocks" not in fake_client.posted[0]


@pytest.mark.django_db
def test_initial_delivery_enforces_may_read_reports() -> None:
    org = Organization.objects.create(name="RBAC Org")
    team = Team.objects.create(organization=org, name="RBAC Team")
    user = User.objects.create_and_join(org, "restricted@example.com", "password123")
    integration = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    SignalUserAutonomyConfig.objects.create(
        user=user,
        slack_notification_integration=integration,
        slack_notification_channel="U123456|@sam",
    )
    report = _create_ready_report_with_reviewer(team, user)

    fake_client = _FakeSlackClient()
    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=True,
        ),
        patch("products.signals.backend.report_access.may_read_reports", return_value=False),
        patch("products.signals.backend.slack_inbox_notifications.ph_scoped_capture"),
    ):
        assert dispatch_inbox_item_notifications(str(report.id), team.id) == 0
        assert fake_client.posted == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "block_reason",
    ["side_effects_disabled", "report_deleted", "flag_disabled", "dm_disabled", "reviewer_removed"],
)
def test_sync_stops_when_gates_opt_out_or_reviewer_removed(block_reason: str) -> None:
    org = Organization.objects.create(name="Stop Org")
    team = Team.objects.create(organization=org, name="Stop Team")
    user = User.objects.create_and_join(org, "stop@example.com", "password123")
    integration = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    autonomy = SignalUserAutonomyConfig.objects.create(
        user=user,
        slack_notification_integration=integration,
        slack_notification_channel="U123456|@sam",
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

    flag_enabled = True
    side_effects_allowed = True
    if block_reason == "side_effects_disabled":
        side_effects_allowed = False
    elif block_reason == "report_deleted":
        report.status = SignalReport.Status.DELETED
        report.save(update_fields=["status"])
    elif block_reason == "flag_disabled":
        flag_enabled = False
    elif block_reason == "dm_disabled":
        autonomy.slack_notification_channel = "C222222|#other"
        autonomy.save(update_fields=["slack_notification_channel"])
    elif block_reason == "reviewer_removed":
        retire_personal_slack_cards_for_user(team_id=team.id, report_id=str(report.id), user_id=user.id)

    fake_client = _FakeSlackClient()
    with (
        patch("posthog.models.integration.slack.WebClient", return_value=fake_client),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=flag_enabled,
        ),
        patch(
            "products.signals.backend.personal_slack_notifications.assignment_side_effects_allowed",
            return_value=side_effects_allowed,
        ),
    ):
        assert sync_personal_slack_report_cards(team_id=team.id, report_id=str(report.id)) == 0
        assert fake_client.updated == []


@pytest.mark.django_db
def test_sync_raises_retry_with_retry_after_on_slack_rate_limit() -> None:
    org = Organization.objects.create(name="Retry Org")
    team = Team.objects.create(organization=org, name="Retry Team")
    user = User.objects.create_and_join(org, "retry@example.com", "password123")
    integration = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id="T123",
        config={"scope": "chat:write,users:read,users:read.email"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    SignalUserAutonomyConfig.objects.create(
        user=user,
        slack_notification_integration=integration,
        slack_notification_channel="U123456|@sam",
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

    class _RateLimitedSlackClient(_FakeSlackClient):
        def chat_update(self, **kwargs: Any) -> dict[str, Any]:
            response = SlackResponse(
                client=None,
                http_verb="POST",
                api_url="https://slack.com/api/chat.update",
                req_args={},
                data={"ok": False, "error": "ratelimited"},
                headers={"Retry-After": "45"},
                status_code=429,
            )
            raise SlackApiError("ratelimited", response)

    with (
        patch("posthog.models.integration.slack.WebClient", return_value=_RateLimitedSlackClient()),
        patch(
            "products.signals.backend.personal_slack_notifications.feature_enabled_or_false",
            return_value=True,
        ),
        pytest.raises(PersonalSlackCardSyncRetry) as exc_info,
    ):
        sync_personal_slack_report_cards(team_id=team.id, report_id=str(report.id), raise_on_transient=True)
    assert exc_info.value.retry_after == 45
