import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.core.exceptions import ValidationError

from slack_sdk.errors import SlackApiError

from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.integration import Integration

from products.signals.backend.facade.api import set_sources
from products.slack_app.backend.logic.feature_tips.state import get_state
from products.slack_app.backend.logic.onboarding import dispatch
from products.slack_app.backend.logic.onboarding.card import (
    edit_onboarding_message,
    plan_onboarding,
    post_onboarding_message,
    remind_onboarding,
)
from products.slack_app.backend.logic.onboarding.interactivity import (
    handle_onboarding_action,
    onboarding_integration_hint,
)
from products.slack_app.backend.logic.onboarding.invite_request import post_org_mismatch_message
from products.slack_app.backend.logic.onboarding.sources_step import NO_PROJECT_ACCESS_TEXT
from products.slack_app.backend.logic.onboarding.tools_step import ToolsStep
from products.slack_app.backend.models import (
    ChannelWelcomeMode,
    SlackSettings,
    SlackThreadTaskMapping,
    UntaggedFollowupMode,
)
from products.slack_app.backend.services.slack_settings import (
    onboarding_status_label,
    reset_onboarding,
    resolve_auto_model_choice,
    resolve_channel_welcome_mode,
    resolve_onboarding,
    resolve_untagged_followup_mode,
    set_auto_model_choice,
    set_untagged_followup_mode,
    update_onboarding,
)
from products.slack_app.backend.services.workspace_integrations import (
    WorkspaceIntegration,
    require_workspace_integration,
)
from products.slack_app.backend.temporal.slack_app_onboarding import SLACK_APP_ONBOARDING_MAX_PLANS_PER_REFRESH
from products.slack_app.backend.tests.conftest import SLACK_TEAM_ID, SLACK_USER_ID
from products.slack_app.backend.tests.helpers import all_block_text

CARD = "products.slack_app.backend.logic.onboarding.card"
CLICKS = "products.slack_app.backend.logic.onboarding.interactivity"
STEP = "products.slack_app.backend.logic.onboarding.step"
MODEL_STEP = "products.slack_app.backend.logic.onboarding.model_step"
INBOX_STEP = "products.slack_app.backend.logic.onboarding.inbox_channel_step"
AI_STEP = "products.slack_app.backend.logic.onboarding.ai_consent_step"
WELCOME_STEP = "products.slack_app.backend.logic.onboarding.channel_welcome_step"
REPLIES_STEP = "products.slack_app.backend.logic.onboarding.replies_step"
LINK_STEP = "products.slack_app.backend.logic.onboarding.link_account_step"
INVITE = "products.slack_app.backend.logic.onboarding.invite_request"
ANALYTICS_CAPTURE = "products.slack_app.backend.analytics.ph_background_capture"
LINK_SCOPES = "chat:write,users:read,users:read.email"
ADMIN_SCOPES = f"{LINK_SCOPES},channels:manage,channels:read,groups:read"


def _install(team, scope: str = LINK_SCOPES) -> WorkspaceIntegration:
    row = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id=SLACK_TEAM_ID,
        config={"scope": scope},
        sensitive_config={"access_token": "xoxb-test"},
    )
    return require_workspace_integration(row.id, SLACK_TEAM_ID)


def _click(integration: WorkspaceIntegration, action_id: str, **value: str) -> dict:
    encoded = json.dumps({"integration_id": integration.id, **value})
    action = (
        {"action_id": action_id, "selected_option": {"value": encoded}}
        if action_id == "slack_onboarding:model"
        else {"action_id": action_id, "value": encoded}
    )
    return {
        "type": "block_actions",
        "team": {"id": SLACK_TEAM_ID},
        "user": {"id": SLACK_USER_ID},
        "response_url": "https://hooks.slack.example/response",
        "actions": [action],
    }


@pytest.fixture(autouse=True)
def without_tools_step() -> Iterator[None]:
    # These tests count a member's steps, so they keep the member's step list fixed. test_steps.py covers this step.
    with patch.object(ToolsStep, "applies", return_value=False):
        yield


@pytest.fixture
def slack_client() -> Iterator[MagicMock]:
    with patch("posthog.models.integration.slack.WebClient") as web_client:
        client = web_client.return_value
        posted = iter(range(1, 100))
        client.chat_postMessage.side_effect = lambda **_: {"channel": "D1", "ts": f"100.{next(posted)}"}
        yield client


@pytest.fixture
def capture() -> Iterator[MagicMock]:
    with patch(f"{CARD}.capture_slack_event") as mock_capture:
        yield mock_capture


def _refresh(integration: WorkspaceIntegration) -> bool:
    for _ in range(SLACK_APP_ONBOARDING_MAX_PLANS_PER_REFRESH):
        plan = plan_onboarding(integration, SLACK_USER_ID)
        for edit in plan.edits:
            edit_onboarding_message(integration, SLACK_USER_ID, edit)
        if plan.post is not None:
            post_onboarding_message(integration, SLACK_USER_ID, plan.post)
        if not plan.plan_again:
            return plan.finished
    return False


def _posts(slack_client: MagicMock) -> list[dict]:
    return [call.kwargs for call in slack_client.chat_postMessage.call_args_list]


def _edits(slack_client: MagicMock) -> dict[str, str]:
    return {
        call.kwargs["ts"]: all_block_text(call.kwargs["blocks"]) for call in slack_client.chat_update.call_args_list
    }


@pytest.mark.django_db
def test_first_open_starts_a_thread_with_the_first_step_and_later_refreshes_post_nothing_new(
    org_team_user, slack_client: MagicMock, capture: MagicMock
) -> None:
    _, team, _ = org_team_user
    integration = _install(team)

    assert _refresh(integration) is False
    assert _refresh(integration) is False

    root, step = _posts(slack_client)
    assert root["channel"] == SLACK_USER_ID and "thread_ts" not in root
    assert f"Hey <@{SLACK_USER_ID}>, I'm PostHog" in all_block_text(root["blocks"])
    assert "▱▱▱  0/3 done" in all_block_text(root["blocks"])
    assert (step["channel"], step["thread_ts"]) == ("D1", "100.1")
    assert f"<@{SLACK_USER_ID}> Step 1/3" in all_block_text(step["blocks"])
    assert "Link your PostHog account" in all_block_text(step["blocks"])
    # The second refresh only renders the shown step again, which keeps its link fresh.
    assert list(_edits(slack_client)) == ["100.2"]
    assert [call.args[1] for call in capture.call_args_list] == [
        "slack app onboarding started",
        "slack app onboarding step shown",
    ]
    assert capture.call_args_list[0].kwargs["planned_steps"] == ["link_account", "model", "replies_in_threads"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "earlier_thread_offset, expected_intro",
    [
        (None, "I'm PostHog, your team's AI agent in Slack"),
        (-timedelta(days=30), "thanks for working with me in Slack"),
        (timedelta(minutes=1), "I'm PostHog, your team's AI agent in Slack"),
    ],
)
def test_intro_skips_the_pitch_for_someone_who_mentioned_the_agent_before_the_start(
    org_team_user, slack_client: MagicMock, earlier_thread_offset: timedelta | None, expected_intro: str
) -> None:
    _, team, _ = org_team_user
    integration = _install(team)
    update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, start=True)
    if earlier_thread_offset is not None:
        state = resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID)
        assert state is not None and state.started_at is not None
        started_at = datetime.fromisoformat(state.started_at)
        task = apps.get_model("tasks", "Task").objects.create(team=team, title="t")
        task_run = apps.get_model("tasks", "TaskRun").objects.create(team=team, task=task)
        mapping = SlackThreadTaskMapping.objects.create(
            team=team,
            integration_id=integration.id,
            slack_workspace_id=SLACK_TEAM_ID,
            channel="C1",
            thread_ts="1.1",
            task=task,
            task_run=task_run,
            mentioning_slack_user_id=SLACK_USER_ID,
        )
        SlackThreadTaskMapping.objects.filter(id=mapping.id).update(created_at=started_at + earlier_thread_offset)

    _refresh(integration)

    root = _posts(slack_client)[0]
    assert expected_intro in all_block_text(root["blocks"])


@pytest.mark.django_db
def test_person_with_nothing_to_set_up_gets_no_thread(
    org_team_user, link_user, slack_client: MagicMock, capture: MagicMock
) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    link_user(user)
    set_auto_model_choice(SLACK_TEAM_ID, SLACK_USER_ID, True)
    set_untagged_followup_mode(SLACK_TEAM_ID, SLACK_USER_ID, UntaggedFollowupMode.ASK)

    assert _refresh(integration) is True

    slack_client.chat_postMessage.assert_not_called()
    state = resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID)
    assert state is not None and state.completed and state.root_ts is None
    capture.assert_not_called()


@pytest.mark.django_db
def test_each_step_is_a_new_reply_and_done_steps_shrink_to_one_line(
    org_team_user, link_user, slack_client: MagicMock, capture: MagicMock
) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    _refresh(integration)

    link_user(user)
    _refresh(integration)
    model_step = _posts(slack_client)[-1]
    edits_after_link = _edits(slack_client)
    update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, skip_step="model")
    assert plan_onboarding(integration, SLACK_USER_ID).status == (
        "2/3 done · current step: replies_in_threads · skipped: model"
    )
    set_untagged_followup_mode(SLACK_TEAM_ID, SLACK_USER_ID, UntaggedFollowupMode.AUTO)
    capture.reset_mock()
    finished = _refresh(integration)

    assert "Step 2/3" in all_block_text(model_step["blocks"]) and model_step["thread_ts"] == "100.1"
    assert ":white_check_mark: PostHog account linked" in edits_after_link["100.2"]
    assert "Link account" not in edits_after_link["100.2"]
    assert "▰▱▱  1/3 done" in edits_after_link["100.1"]
    ready = _posts(slack_client)[-1]
    edits = _edits(slack_client)
    assert finished is True
    assert ready["thread_ts"] == "100.1"
    assert "You skipped: Your model" in all_block_text(ready["blocks"])
    assert "Skipped: Your model" in edits["100.3"] and "Pick a model" not in edits["100.3"]
    assert edits["100.1"].startswith(f":tada: You're all set, <@{SLACK_USER_ID}>!")
    capture.assert_called_once_with(
        integration, "slack app onboarding completed", slack_user_id=SLACK_USER_ID, skipped_steps=["model"]
    )
    posts_before = slack_client.chat_postMessage.call_count
    assert _refresh(integration) is True
    assert slack_client.chat_postMessage.call_count == posts_before

    # Staff can reset a person from Django admin, and the next trigger then starts a new thread.
    settings = SlackSettings.objects.get(slack_workspace_id=SLACK_TEAM_ID, slack_user_id=SLACK_USER_ID)
    assert onboarding_status_label(settings.onboarding) == "Done"
    assert reset_onboarding([settings.id]) == 1
    _refresh(integration)
    assert "thread_ts" not in _posts(slack_client)[posts_before]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "action_id, value, check",
    [
        ("slack_onboarding:auto_model", {}, lambda: resolve_auto_model_choice(SLACK_TEAM_ID, SLACK_USER_ID)),
        (
            "slack_onboarding:replies:never",
            {"mode": "never"},
            lambda: resolve_untagged_followup_mode_for_test() == UntaggedFollowupMode.NEVER,
        ),
        ("slack_onboarding:skip", {"step": "model"}, lambda: _skipped() == ("model",)),
    ],
)
def test_card_clicks_save_the_choice_and_refresh_the_card(action_id: str, value: dict, check, org_team_user) -> None:
    _, team, _ = org_team_user
    integration = _install(team)

    with patch(f"{CLICKS}.request_onboarding") as refresh, patch(f"{CLICKS}.capture_slack_event"):
        response = handle_onboarding_action(_click(integration, action_id, **value))

    assert response.status_code == 200
    assert check()
    refresh.assert_called_once_with(integration, SLACK_USER_ID, may_start=False)


@pytest.mark.django_db
@pytest.mark.parametrize("workspace_admin", [True, False])
def test_only_a_workspace_admin_can_set_the_channel_welcome(
    workspace_admin: bool, org_team_user, slack_workspace_admin: MagicMock
) -> None:
    _, team, _ = org_team_user
    integration = _install(team)
    slack_workspace_admin.return_value = workspace_admin

    with (
        patch(f"{CLICKS}.request_onboarding") as refresh,
        patch(f"{CLICKS}.post_response_url") as reply,
        patch(f"{STEP}.capture_slack_event"),
        patch(f"{WELCOME_STEP}.capture_setting_changed") as captured,
    ):
        handle_onboarding_action(_click(integration, "slack_onboarding:channel_welcome:off", mode="off"))

    expected = ChannelWelcomeMode.OFF if workspace_admin else ChannelWelcomeMode.CHANNEL
    assert resolve_channel_welcome_mode(SLACK_TEAM_ID) == expected
    assert refresh.called is workspace_admin
    assert reply.called is not workspace_admin
    assert captured.called is workspace_admin


@pytest.mark.django_db
def test_picking_a_replies_mode_stores_it_and_captures_the_change(org_team_user) -> None:
    _, team, _ = org_team_user
    integration = _install(team)

    with (
        patch(f"{CLICKS}.request_onboarding"),
        patch(f"{STEP}.capture_slack_event"),
        patch(f"{REPLIES_STEP}.capture_setting_changed") as captured,
    ):
        handle_onboarding_action(_click(integration, "slack_onboarding:replies:auto", mode="auto"))

    assert resolve_untagged_followup_mode(integration, SLACK_USER_ID) == UntaggedFollowupMode.AUTO
    assert (captured.call_args.kwargs["setting"], captured.call_args.kwargs["source"]) == (
        "untagged_replies",
        "onboarding",
    )


@pytest.mark.django_db
def test_the_link_step_cannot_be_skipped(org_team_user) -> None:
    _, team, _ = org_team_user
    integration = _install(team)

    with patch(f"{CLICKS}.request_onboarding"):
        handle_onboarding_action(_click(integration, "slack_onboarding:skip", step="link_account"))

    assert resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID) is None


@pytest.mark.django_db
def test_a_model_that_cannot_be_saved_tells_the_person_why(org_team_user) -> None:
    _, team, _ = org_team_user
    integration = _install(team)
    model = "claude-opus-example"

    with (
        patch(f"{MODEL_STEP}.offered_personal_models", return_value=[MagicMock(model=model)]),
        patch(f"{MODEL_STEP}.set_personal_model", side_effect=ValidationError("Link your PostHog account first.")),
        patch(f"{CLICKS}.request_onboarding") as refresh,
        patch(f"{CLICKS}.post_response_url") as reply,
    ):
        payload = _click(integration, "slack_onboarding:model", model=model)
        assert onboarding_integration_hint(payload) == integration.id
        handle_onboarding_action(payload)

    assert reply.call_args.args[1]["text"] == "Link your PostHog account first."
    assert reply.call_args.args[1]["response_type"] == "ephemeral"
    refresh.assert_not_called()


@pytest.mark.django_db
def test_a_model_the_person_is_not_offered_cannot_be_picked(org_team_user) -> None:
    _, team, _ = org_team_user
    integration = _install(team)

    with (
        patch(
            f"{MODEL_STEP}.offered_personal_models", return_value=[MagicMock(model="claude-sonnet-example")]
        ) as offered,
        patch(f"{MODEL_STEP}.set_personal_model") as save,
        patch(f"{CLICKS}.request_onboarding") as refresh,
        patch(f"{CLICKS}.post_response_url") as reply,
    ):
        handle_onboarding_action(_click(integration, "slack_onboarding:model", model="claude-opus-example"))

    offered.assert_called_once_with(integration, SLACK_USER_ID)
    assert reply.call_args.args[1]["text"] == "That model is no longer available. Pick another one."
    save.assert_not_called()
    refresh.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "stored, may_start, flag_on, start_only, starts",
    [
        ("none", True, True, False, True),
        ("none", True, False, False, False),
        ("none", False, True, False, False),
        ("open", False, False, False, True),
        ("completed", True, True, False, False),
        ("none", True, True, True, True),
        ("open", True, True, True, False),
        # A start that failed after the state was stored has no thread yet, so the next mention tries again.
        ("failed_start", True, True, True, True),
        # The work focus stores its outcome in the same field, which is not an onboarding that started.
        ("work_focus_only", True, False, False, False),
    ],
)
def test_only_people_with_onboarding_left_start_the_workflow(
    stored: str, may_start: bool, flag_on: bool, start_only: bool, starts: bool, org_team_user
) -> None:
    _, team, _ = org_team_user
    integration = _install(team)
    if stored == "open":
        update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, root=("D1", "100.1"))
    elif stored == "completed":
        update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, completed_reason="finished")
    elif stored == "failed_start":
        update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, start=True)
    elif stored == "work_focus_only":
        update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, work_focus_outcome="sent")

    with (
        patch.object(dispatch, "is_slack_app_onboarding_enabled", return_value=flag_on),
        patch.object(dispatch, "_signal_with_start") as start,
    ):
        dispatch.request_onboarding(integration, SLACK_USER_ID, may_start=may_start, start_only=start_only)

    assert start.called is starts
    if stored == "none":
        state = resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID)
        assert (state is not None and state.started_at is not None) is starts


def resolve_untagged_followup_mode_for_test() -> UntaggedFollowupMode:
    integration = require_workspace_integration(Integration.objects.get(integration_id=SLACK_TEAM_ID).id, SLACK_TEAM_ID)
    return resolve_untagged_followup_mode(integration, SLACK_USER_ID)


def _skipped() -> tuple[str, ...]:
    state = resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID)
    return state.skipped if state else ()


@pytest.mark.django_db
def test_a_workspace_admin_also_gets_the_workspace_steps_after_linking(
    org_team_user, link_user, slack_workspace_admin: MagicMock, slack_client: MagicMock, capture: MagicMock
) -> None:
    org, team, user = org_team_user
    OrganizationMembership.objects.filter(user=user, organization=org).update(level=OrganizationMembership.Level.ADMIN)
    Organization.objects.filter(id=org.id).update(is_ai_data_processing_approved=False)
    integration = _install(team, scope=ADMIN_SCOPES)
    slack_workspace_admin.return_value = True

    _refresh(integration)
    link_user(user)
    _refresh(integration)

    assert plan_onboarding(integration, SLACK_USER_ID).status == ("1/8 done · current step: ai_consent · skipped: none")
    second_step = all_block_text(_posts(slack_client)[-1]["blocks"])
    assert f"<@{SLACK_USER_ID}> Step 2/8" in second_step and "Allow AI data processing" in second_step


@pytest.mark.django_db
def test_steps_done_before_the_thread_are_left_out_of_the_numbering(
    org_team_user, link_user, slack_client: MagicMock, capture: MagicMock
) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    set_auto_model_choice(SLACK_TEAM_ID, SLACK_USER_ID, True)
    set_untagged_followup_mode(SLACK_TEAM_ID, SLACK_USER_ID, UntaggedFollowupMode.ASK)

    _refresh(integration)
    link_user(user)
    finished = _refresh(integration)

    root, link_step, ready = _posts(slack_client)
    assert "0/1 done" in all_block_text(root["blocks"])
    assert f"<@{SLACK_USER_ID}> Step 1/1" in all_block_text(link_step["blocks"])
    assert finished is True and ready["thread_ts"] == "100.1"
    assert "You're all set" in _edits(slack_client)["100.1"]


@pytest.mark.django_db
def test_a_step_set_elsewhere_keeps_its_number_and_shows_as_checked_in_the_thread(
    org_team_user, link_user, slack_client: MagicMock, capture: MagicMock
) -> None:
    _, team, user = org_team_user
    integration = _install(team)

    _refresh(integration)
    link_user(user)
    set_auto_model_choice(SLACK_TEAM_ID, SLACK_USER_ID, True)
    _refresh(integration)

    assert f"<@{SLACK_USER_ID}> Step 3/3" in all_block_text(_posts(slack_client)[-1]["blocks"])
    edits = _edits(slack_client)
    # The link reply shrinks to one line and keeps the model step under it, so both stay in the thread.
    assert ":white_check_mark: PostHog account linked" in edits["100.2"]
    assert ":white_check_mark: Your model: already set" in edits["100.2"]
    assert "▰▰▱  2/3 done" in edits["100.1"]


@pytest.mark.parametrize(
    "linked, daily_focus, expected_start, expected_end, expected_link_source",
    [
        (
            True,
            False,
            "Next in your PostHog setup: Your model.",
            "Pick it up above when you have a minute, or skip the steps you don't need.",
            None,
        ),
        (
            False,
            False,
            "Next in your PostHog setup: Link your PostHog account. Then I can answer questions about your "
            "product data, like _how many people signed up this week?_",
            "_how many people signed up this week?_",
            "reminder",
        ),
        (
            False,
            True,
            "Next in your PostHog setup: Link your PostHog account.",
            "_how many people signed up this week?_",
            "reminder",
        ),
    ],
)
@pytest.mark.django_db
def test_a_stalled_thread_gets_one_reminder_that_names_the_waiting_step(
    org_team_user,
    link_user,
    slack_client: MagicMock,
    capture: MagicMock,
    linked: bool,
    daily_focus: bool,
    expected_start: str,
    expected_end: str,
    expected_link_source: str | None,
) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    with patch(f"{LINK_STEP}.is_slack_app_daily_focus_enabled", return_value=daily_focus):
        _refresh(integration)
        if linked:
            link_user(user)
            _refresh(integration)
        posts_before = slack_client.chat_postMessage.call_count

        remind_onboarding(integration, SLACK_USER_ID)
        remind_onboarding(integration, SLACK_USER_ID)

    assert slack_client.chat_postMessage.call_count == posts_before + 1
    reminder = _posts(slack_client)[-1]
    assert reminder["thread_ts"] == "100.1"
    assert reminder["text"].startswith(f"<@{SLACK_USER_ID}> {expected_start}")
    assert reminder["text"].endswith(expected_end)
    buttons = [el for block in reminder["blocks"] if block["type"] == "actions" for el in block["elements"]]
    assert [json.loads(button["value"]).get("source") for button in buttons] == (
        [expected_link_source] if expected_link_source else []
    )
    assert all(button["url"].startswith("http") for button in buttons)
    # The link starts the work focus, so a reminder with a Link account button discloses it like the card does.
    assert ("I read your recent Slack messages" in all_block_text(reminder["blocks"])) is daily_focus


@pytest.mark.django_db
def test_a_deleted_top_message_starts_a_new_thread(
    org_team_user, link_user, slack_client: MagicMock, capture: MagicMock
) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    _refresh(integration)
    slack_client.chat_update.side_effect = SlackApiError(
        "message_not_found", {"ok": False, "error": "message_not_found"}
    )
    link_user(user)

    with patch(f"{CARD}.request_onboarding") as plan_again:
        _refresh(integration)
    slack_client.chat_update.side_effect = None
    _refresh(integration)

    assert plan_again.called
    old_root, _, new_root, next_step = _posts(slack_client)
    assert "thread_ts" not in new_root and "0/2 done" in all_block_text(new_root["blocks"])
    assert next_step["thread_ts"] == "100.3" and "Choose your model" in all_block_text(next_step["blocks"])


@pytest.mark.django_db
def test_an_org_admin_who_links_later_gets_ai_consent_at_the_end(
    org_team_user, link_user, slack_client: MagicMock, capture: MagicMock
) -> None:
    org, team, user = org_team_user
    OrganizationMembership.objects.filter(user=user, organization=org).update(level=OrganizationMembership.Level.ADMIN)
    Organization.objects.filter(id=org.id).update(is_ai_data_processing_approved=False)
    integration = _install(team)

    _refresh(integration)
    link_user(user)
    _refresh(integration)

    state = resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID)
    assert state is not None and state.planned == ("link_account", "model", "replies_in_threads", "ai_consent")
    assert f"<@{SLACK_USER_ID}> Step 2/4" in all_block_text(_posts(slack_client)[-1]["blocks"])


@pytest.mark.django_db
@pytest.mark.parametrize(
    "action, org_admin, refreshes, message",
    [
        ("ai_consent", True, True, None),
        ("ai_consent", False, False, "Only an organization admin can allow AI data processing."),
        ("inbox_join", True, True, None),
        ("inbox_join_fails", True, False, "I couldn't add you to #posthog-inbox."),
        ("sources", True, False, None),
        ("sources_no_access", True, False, NO_PROJECT_ACCESS_TEXT),
        ("continue", True, True, None),
        ("continue_done", True, True, None),
    ],
)
def test_workspace_step_clicks(
    action: str, org_admin: bool, refreshes: bool, message: str | None, org_team_user, link_user
) -> None:
    org, team, user = org_team_user
    Organization.objects.filter(id=org.id).update(is_ai_data_processing_approved=False)
    if org_admin:
        OrganizationMembership.objects.filter(user=user, organization=org).update(
            level=OrganizationMembership.Level.ADMIN
        )
    if action == "sources_no_access":
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        Integration.objects.create(team=other_team, kind="slack", integration_id=SLACK_TEAM_ID, config={})
        OrganizationMembership.objects.filter(user=user, organization=org).update(organization=other_org)
    link_user(user)
    integration = _install(team, scope=ADMIN_SCOPES)
    if action == "continue_done":
        set_sources(team.id, user.id, ["error_tracking"])
    if action.startswith("sources"):
        payload = _click(integration, "slack_onboarding:sources")
        payload["actions"] = [
            {
                "action_id": "slack_onboarding:sources",
                "block_id": f"slack_onboarding_sources:{integration.id}",
                "selected_options": [{"value": "session_replay"}],
            }
        ]
    else:
        action_id = action.removesuffix("_fails").removesuffix("_done")
        payload = _click(integration, f"slack_onboarding:{action_id}", step="sources")

    with (
        patch(f"{CLICKS}.request_onboarding") as refresh,
        patch(f"{CLICKS}.post_response_url") as reply,
        patch(f"{CLICKS}.capture_slack_event"),
        patch(f"{STEP}.capture_slack_event") as capture_completed,
        patch(f"{AI_STEP}.start_work_focus") as work_focus,
        patch(f"{INBOX_STEP}.ensure_inbox_channel", return_value=("C_INBOX", "#posthog-inbox")),
        patch(f"{INBOX_STEP}.invite_user_to_inbox", return_value=action != "inbox_join_fails") as invite,
        patch("products.signals.backend.facade.api.set_sources") as set_sources_mock,
    ):
        handle_onboarding_action(payload)

    assert refresh.called is refreshes
    assert (reply.call_args.args[1]["text"].split(" Create")[0] if reply.called else None) == message
    if action == "ai_consent":
        org.refresh_from_db()
        assert org.is_ai_data_processing_approved is org_admin
        # The work focus waits for consent, so allowing it starts the work focus for the admin.
        assert work_focus.called is org_admin
    if action == "inbox_join":
        invite.assert_called_once_with(integration, "C_INBOX", SLACK_USER_ID)
        assert "inbox_channel" in get_state(SLACK_TEAM_ID, SLACK_USER_ID).used
    if action == "sources":
        set_sources_mock.assert_called_once_with(team.id, user.id, ["session_replay"])
    if action == "sources_no_access":
        set_sources_mock.assert_not_called()
    completed = [(c.args[1], c.kwargs["step"], c.kwargs.get("sources")) for c in capture_completed.call_args_list]
    if action == "continue":
        # Continue with no signal ticked closes the step, so the thread moves on.
        assert _skipped() == ("sources",)
        assert completed == []
    if action == "continue_done":
        assert _skipped() == ()
        assert completed == [("slack app onboarding step completed", "sources", ["error_tracking"])]


def _record_replies(replies: list[str]) -> Any:
    return patch(f"{CLICKS}.post_response_url", side_effect=lambda _url, body: replies.append(body["text"]))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "action_id, source, replies_with_a_new_link",
    [
        ("slack_onboarding:link_account", "setup_card", False),
        ("slack_onboarding:link_again", "org_mismatch", True),
    ],
)
def test_a_click_on_link_account_is_counted(
    action_id: str, source: str, replies_with_a_new_link: bool, org_team_user
) -> None:
    _, team, _ = org_team_user
    integration = _install(team)
    events: list[dict] = []
    replies: list[str] = []

    with patch(ANALYTICS_CAPTURE, return_value=lambda **sent: events.append(sent)), _record_replies(replies):
        response = handle_onboarding_action(_click(integration, action_id, source=source))

    assert response.status_code == 200
    assert [(sent["event"], sent["properties"]["source"]) for sent in events] == [
        ("slack app link account clicked", source)
    ]
    assert [("/complete/slack-link/start/?state=" in reply) for reply in replies] == (
        [True] if replies_with_a_new_link else []
    )


def _invite_request_click(integration: WorkspaceIntegration, slack_client: MagicMock, requester: User) -> dict:
    post_org_mismatch_message(integration, SLACK_USER_ID, requester)
    ask = _posts(slack_client)[-1]["blocks"][1]["elements"][0]
    return {
        "type": "block_actions",
        "team": {"id": SLACK_TEAM_ID},
        "user": {"id": SLACK_USER_ID},
        "response_url": "https://hooks.slack.example/response",
        "actions": [{"action_id": ask["action_id"], "value": ask["value"]}],
    }


@pytest.mark.django_db
def test_an_invite_request_goes_once_to_the_admins_who_linked_this_workspace(
    org_team_user, link_user, slack_client: MagicMock
) -> None:
    org, team, member = org_team_user
    integration = _install(team)
    requester = User.objects.create(email="outsider@example.com", distinct_id="outsider-1")
    admin = User.objects.create(email="admin@example.com", distinct_id="admin-1")
    OrganizationMembership.objects.create(user=admin, organization=org, level=OrganizationMembership.Level.ADMIN)
    link_user(admin, slack_user_id="UADMIN")
    link_user(admin, slack_user_id="UADMIN_ELSEWHERE", slack_team_id="T-other")
    link_user(member, slack_user_id="UMEMBER")
    click = _invite_request_click(integration, slack_client, requester)
    replies: list[str] = []

    with _record_replies(replies), patch(f"{INVITE}.capture_slack_event"):
        posts_before = len(_posts(slack_client))
        handle_onboarding_action(click)
        first_posts = _posts(slack_client)[posts_before:]
        handle_onboarding_action(click)

    assert [post["channel"] for post in first_posts] == ["UADMIN"]
    assert "outsider@example.com" in first_posts[0]["text"]
    invite_url = first_posts[0]["blocks"][1]["elements"][0]["url"]
    assert invite_url.endswith(f"/project/{team.id}/settings/organization-members")
    assert len(_posts(slack_client)) == posts_before + 1
    assert replies[0].startswith("I asked the admins of Test Org")
    assert replies[1].startswith("You already asked")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case, expected_reply",
    [
        ("clicked_by_another_slack_user", "This request has expired"),
        ("already_a_member", "You're already a member"),
        ("no_linked_admin", "No admin of Test Org has linked"),
    ],
)
def test_an_invite_request_reaches_no_admin_when_it_should_not(
    case: str, expected_reply: str, org_team_user, link_user, slack_client: MagicMock
) -> None:
    org, team, _ = org_team_user
    integration = _install(team)
    requester = User.objects.create(email="outsider@example.com", distinct_id="outsider-1")
    if case != "no_linked_admin":
        admin = User.objects.create(email="admin@example.com", distinct_id="admin-1")
        OrganizationMembership.objects.create(user=admin, organization=org, level=OrganizationMembership.Level.ADMIN)
        link_user(admin, slack_user_id="UADMIN")
    click = _invite_request_click(integration, slack_client, requester)
    if case == "clicked_by_another_slack_user":
        click["user"]["id"] = "UOTHER"
    if case == "already_a_member":
        OrganizationMembership.objects.create(user=requester, organization=org)

    replies: list[str] = []

    with _record_replies(replies), patch(f"{INVITE}.capture_slack_event"):
        posts_before = len(_posts(slack_client))
        handle_onboarding_action(click)

    assert len(_posts(slack_client)) == posts_before
    assert len(replies) == 1
    assert replies[0].startswith(expected_reply)


@pytest.mark.django_db
def test_an_invite_request_that_no_admin_got_can_be_sent_again(
    org_team_user, link_user, slack_client: MagicMock
) -> None:
    org, team, _ = org_team_user
    integration = _install(team)
    requester = User.objects.create(email="outsider@example.com", distinct_id="outsider-1")
    admin = User.objects.create(email="admin@example.com", distinct_id="admin-1")
    OrganizationMembership.objects.create(user=admin, organization=org, level=OrganizationMembership.Level.ADMIN)
    link_user(admin, slack_user_id="UADMIN")
    click = _invite_request_click(integration, slack_client, requester)
    delivered = slack_client.chat_postMessage.side_effect
    replies: list[str] = []

    with _record_replies(replies), patch(f"{INVITE}.capture_slack_event"):
        slack_client.chat_postMessage.side_effect = TimeoutError("timed out")
        handle_onboarding_action(click)
        slack_client.chat_postMessage.side_effect = delivered
        handle_onboarding_action(click)

    assert replies[0].startswith("I couldn't send your request")
    assert replies[1].startswith("I asked the admins of Test Org")
