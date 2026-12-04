import json
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import override_settings

from rest_framework.test import APIClient

from posthog.models import Organization, OrganizationMembership
from posthog.models.integration import Integration

from products.slack_app.backend.logic.daily_focus import (
    DAILY_FOCUS_OFF_ACTION_ID,
    daily_focus_footer_block,
    resolve_daily_focus,
)
from products.slack_app.backend.logic.onboarding.work_focus import (
    WorkFocus,
    WorkFocusSuggestion,
    WorkFocusSummaryItem,
    find_and_send_daily_focus,
    find_and_send_work_focus,
    send_onboarding_focus,
    start_work_focus,
    work_focus_blocks,
)
from products.slack_app.backend.models import SlackDailyFocus
from products.slack_app.backend.services.slack_settings import resolve_onboarding, update_onboarding
from products.slack_app.backend.services.workspace_integrations import (
    WorkspaceIntegration,
    require_workspace_integration,
)
from products.slack_app.backend.tests.conftest import SLACK_TEAM_ID, SLACK_USER_ID
from products.slack_app.backend.tests.helpers import action_ids, all_block_text, sign_slack_request

WORK_FOCUS = "products.slack_app.backend.logic.onboarding.work_focus"
AGENT = "products.slack_app.backend.logic.onboarding.daily_focus_agent"
MONDAY = datetime(2026, 11, 9, 10, 0, tzinfo=UTC)
REQUEST = "Find out why churn by plan looks wrong for the enterprise plan, and fix the query."
SINCE = datetime(2026, 11, 6, 8, 0, tzinfo=UTC)
# Monday 09:00 in Prague, the run the sweep claimed.
RUN_AT = datetime(2026, 11, 9, 8, 0, tzinfo=UTC)
FOCUS = WorkFocus(
    intro="👀 Churn by plan.", suggestions=[WorkFocusSuggestion(offer="Want me to dig in?", request=REQUEST)]
)


def _install(team) -> WorkspaceIntegration:
    row = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id=SLACK_TEAM_ID,
        config={"scope": "chat:write,im:history"},
        sensitive_config={"access_token": "xoxb-test"},
    )
    return require_workspace_integration(row.id, SLACK_TEAM_ID)


@pytest.fixture
def agent(org_team_user) -> Iterator[dict[str, MagicMock]]:
    """The agent can run for the person. A test that needs it unavailable sets the owner to None."""
    _, _, user = org_team_user
    with (
        patch(f"{AGENT}.agent_owner_id", return_value=user.id) as owner,
        # The Temporal client is the boundary: the workflow it starts is what the run hands over.
        patch(f"{AGENT}.start_work_focus_agent") as onboarding,
        patch(f"{AGENT}.start_daily_focus_agent") as daily,
    ):
        yield {"owner": owner, "onboarding": onboarding, "daily": daily}


@pytest.mark.django_db
@pytest.mark.parametrize("available", [True, False], ids=["agent available", "agent unavailable"])
def test_the_first_work_focus_starts_the_agent_once_and_only_when_it_can_run(
    available: bool, org_team_user, link_user, agent: dict[str, MagicMock]
) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    link_user(user, user_scopes="users:read")
    if not available:
        agent["owner"].return_value = None

    claims: list = []
    # The agent run can start before the dispatch returns, so the claim it reads must already be stored.
    agent["onboarding"].side_effect = lambda *_: claims.append(resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID))

    with patch(f"{WORK_FOCUS}._start_workflow") as started:
        start_work_focus(integration, SLACK_USER_ID)
    first = find_and_send_work_focus(integration, SLACK_USER_ID)
    # An open claim starts the agent again, which finds the same run by its id or retries one that failed.
    second = find_and_send_work_focus(integration, SLACK_USER_ID)

    assert started.called is available
    state = resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID)
    if available:
        assert (first, second) == ("agent_started", "agent_started")
        assert [claim.work_focus_outcome for claim in claims] == ["agent_started", "agent_started"]
        update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, work_focus_outcome="sent")
        assert find_and_send_work_focus(integration, SLACK_USER_ID) == "already_done"
    else:
        # Nothing is stored, so a later trigger can still run it once the flag is on and the Slack MCP works.
        assert (first, second) == ("agent_unavailable", "agent_unavailable")
        agent["onboarding"].assert_not_called()
        assert state is None


@pytest.mark.django_db
@pytest.mark.parametrize("reason", ["no_project_access", "no_ai_consent", "out_of_ai_credits"])
def test_runs_that_cannot_finish_yet_store_nothing_so_they_run_later(
    reason: str, org_team_user, link_user, agent: dict[str, MagicMock]
) -> None:
    org, team, user = org_team_user
    integration = _install(team)
    link_user(user, user_scopes="users:read")
    if reason == "no_project_access":
        OrganizationMembership.objects.filter(user=user).delete()
    if reason == "no_ai_consent":
        Organization.objects.filter(id=org.id).update(is_ai_data_processing_approved=False)

    with patch("ee.billing.quota_limiting.is_team_over_ai_credit_budget", return_value=reason == "out_of_ai_credits"):
        assert find_and_send_work_focus(integration, SLACK_USER_ID) == reason

    agent["onboarding"].assert_not_called()
    assert resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "chose_before, quiet, turns_on",
    [
        (None, False, True),
        # A quiet day sends no DM, but the link step promised the daily runs, so they still start.
        (None, True, True),
        (False, False, False),
    ],
)
def test_the_onboarding_turns_the_daily_work_focus_on_unless_the_person_chose(
    chose_before: bool | None, quiet: bool, turns_on: bool, org_team_user
) -> None:
    _, team, _ = org_team_user
    integration = _install(team)
    if chose_before is not None:
        SlackDailyFocus.objects.for_team(team.id).create(
            team=team, slack_workspace_id=SLACK_TEAM_ID, slack_user_id=SLACK_USER_ID, integration_id=integration.id
        )
    focus = WorkFocus(intro="👀 Quiet.", suggestions=[]) if quiet else FOCUS

    with (
        patch(f"{WORK_FOCUS}.SlackIntegration") as bot,
        patch(f"{WORK_FOCUS}.person_zone", return_value=ZoneInfo("Europe/Prague")),
        patch("products.slack_app.backend.logic.daily_focus.person_zone", return_value=ZoneInfo("Europe/Prague")),
        patch("products.slack_app.backend.logic.daily_focus.capture_slack_event"),
        patch(f"{WORK_FOCUS}.capture_slack_event"),
    ):
        outcome = send_onboarding_focus(integration, SLACK_USER_ID, focus, since=SINCE, zone=ZoneInfo("Europe/Prague"))

    assert resolve_daily_focus(SLACK_TEAM_ID, SLACK_USER_ID).enabled is turns_on
    posts = bot.return_value.client.chat_postMessage.call_args_list
    if quiet:
        assert outcome == "nothing_actionable" and posts == []
        return
    assert outcome == "sent"
    assert (DAILY_FOCUS_OFF_ACTION_ID in action_ids(posts[0].kwargs["blocks"])) is turns_on


def _turn_on_daily(integration: WorkspaceIntegration) -> None:
    SlackDailyFocus.objects.for_team(integration.team_id).create(
        team_id=integration.team_id,
        slack_workspace_id=SLACK_TEAM_ID,
        slack_user_id=SLACK_USER_ID,
        integration_id=integration.id,
        last_run_at=RUN_AT,
        next_run_at=datetime(2026, 11, 10, 8, 0, tzinfo=UTC),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "reason", ["turned_off", "superseded", "agent_unavailable", "no_project_access", "out_of_ai_credits"]
)
def test_a_daily_run_starts_no_agent_when_it_cannot_or_need_not_run(
    reason: str, org_team_user, link_user, agent: dict[str, MagicMock]
) -> None:
    _, team, user = org_team_user
    cache.clear()
    integration = _install(team)
    link_user(user, user_scopes="users:read")
    _turn_on_daily(integration)
    if reason == "turned_off":
        SlackDailyFocus.objects.unscoped().update(next_run_at=None)
    if reason == "superseded":
        # Tuesday's sweep claimed its run while Monday's retry waited, so Monday's retry sends nothing.
        SlackDailyFocus.objects.unscoped().update(last_run_at=RUN_AT + timedelta(days=1))
    if reason == "agent_unavailable":
        agent["owner"].return_value = None
    if reason == "no_project_access":
        OrganizationMembership.objects.filter(user=user).delete()

    with patch("ee.billing.quota_limiting.is_team_over_ai_credit_budget", return_value=reason == "out_of_ai_credits"):
        outcome = find_and_send_daily_focus(integration, SLACK_USER_ID, since=SINCE, run_at=RUN_AT)

    assert outcome == reason
    # None of these starts a sandbox, so a run that cannot send spends no AI credits.
    agent["daily"].assert_not_called()


@pytest.mark.django_db
@override_settings(DEBUG=True)
@patch("products.slack_app.backend.api.SlackIntegration")
def test_do_it_shows_the_request_and_only_start_runs_it_once(mock_slack_cls: MagicMock, org_team_user) -> None:
    _, team, user = org_team_user
    cache.clear()
    integration = _install(team)
    secret = "work-focus-test-secret"
    mock_slack_cls.slack_config.return_value = {"SLACK_APP_SIGNING_SECRET": secret}
    bot = mock_slack_cls.return_value.client
    bot.chat_postMessage.return_value = {"channel": "D1", "ts": "1700.1"}
    source = "https://example.slack.com/archives/C1/p1"
    focus = WorkFocus(
        intro="Looks like your week is about churn.",
        suggestions=[
            WorkFocusSuggestion(
                offer="Want me to dig in?",
                request=REQUEST,
                source_permalink=source,
                source_author_id="U_ANDY",
                source_channel_name="product",
            ),
            WorkFocusSuggestion(offer="Want me to check signups?", request="Check signups."),
        ],
    )
    blocks = work_focus_blocks(integration, focus, SLACK_USER_ID, privacy="Each one starts its own thread.")

    def click(message_ts: str, message_blocks: list[dict], button: dict, block_id: str | None = None) -> None:
        payload = {
            "type": "block_actions",
            "team": {"id": SLACK_TEAM_ID},
            "user": {"id": SLACK_USER_ID},
            "container": {"type": "message", "channel_id": "D1", "message_ts": message_ts},
            "message": {"ts": message_ts, "text": "dm", "blocks": message_blocks},
            "actions": [{"action_id": button["action_id"], "block_id": block_id, "value": button["value"]}],
        }
        body = f"payload={json.dumps(payload)}"
        signed = sign_slack_request(body.encode(), secret)
        response = APIClient().post(
            "/slack/interactivity-callback/",
            data=body,
            content_type="application/x-www-form-urlencoded",
            headers={"x-slack-signature": signed.signature, "x-slack-request-timestamp": signed.timestamp},
        )
        assert response.status_code == 200

    with (
        patch("products.slack_app.backend.api._is_org_member", return_value=user),
        patch("products.slack_app.backend.api._can_access_team", return_value=True),
        patch("products.slack_app.backend.api._start_mention_workflow") as start,
        patch("products.slack_app.backend.api.capture_slack_event"),
    ):
        for _ in range(2):
            click("1690.1", blocks, blocks[1]["accessory"], blocks[1]["block_id"])
        # The agent writes the request from other people's messages too, so nothing runs before the person reads it.
        start.assert_not_called()
        bot.chat_postMessage.assert_called_once()
        review = bot.chat_postMessage.call_args.kwargs
        shown = all_block_text(review["blocks"])
        assert REQUEST in shown and f"<{source}|Here's the thread> with <@U_ANDY> in #product" in shown
        assert review["unfurl_links"] is False
        opened = bot.chat_update.call_args.kwargs["blocks"]
        assert "accessory" not in opened[1] and "Opened below" in opened[1]["text"]["text"]
        assert "accessory" in opened[2]

        start_button = review["blocks"][-1]["elements"][0]
        for _ in range(2):
            click("1700.1", review["blocks"], start_button, "review_actions")

    start.assert_called_once()
    assert start.call_args.args[0] == {
        "type": "message",
        "user": SLACK_USER_ID,
        "channel": "D1",
        "ts": "1700.1",
        "thread_ts": "1700.1",
        "text": f"{REQUEST}\n\nThe Slack message this came from: {source}",
    }
    started = bot.chat_update.call_args.kwargs["blocks"]
    assert all(block["type"] != "actions" for block in started) and "Started" in all_block_text(started)


@pytest.mark.django_db
@override_settings(DEBUG=True)
@patch("products.slack_app.backend.api.SlackIntegration")
def test_turn_off_in_the_dm_stops_the_daily_work_focus_and_says_so(mock_slack_cls: MagicMock, org_team_user) -> None:
    _, team, _ = org_team_user
    integration = _install(team)
    _turn_on_daily(integration)
    secret = "daily-focus-test-secret"
    mock_slack_cls.slack_config.return_value = {"SLACK_APP_SIGNING_SECRET": secret}
    footer = daily_focus_footer_block(integration, time(9, 0), ZoneInfo("Europe/Prague"), first=False)
    payload = {
        "type": "block_actions",
        "team": {"id": SLACK_TEAM_ID},
        "user": {"id": SLACK_USER_ID},
        "container": {"type": "message", "channel_id": "D1", "message_ts": "1700.1"},
        "message": {"ts": "1700.1", "text": "dm", "blocks": [footer]},
        "actions": [{"action_id": DAILY_FOCUS_OFF_ACTION_ID, "value": footer["accessory"]["value"]}],
    }
    body = f"payload={json.dumps(payload)}"
    signed = sign_slack_request(body.encode(), secret)

    with patch("products.slack_app.backend.logic.daily_focus.capture_slack_event"):
        response = APIClient().post(
            "/slack/interactivity-callback/",
            data=body,
            content_type="application/x-www-form-urlencoded",
            headers={"x-slack-signature": signed.signature, "x-slack-request-timestamp": signed.timestamp},
        )

    assert response.status_code == 200
    assert resolve_daily_focus(SLACK_TEAM_ID, SLACK_USER_ID).enabled is False
    updated = mock_slack_cls.return_value.client.chat_update.call_args.kwargs["blocks"]
    assert action_ids(updated) == [] and "daily work focus is off" in all_block_text(updated)


def test_agent_text_cannot_carry_a_link_or_a_broadcast_but_keeps_mentions() -> None:
    focus = WorkFocus(
        intro="<!channel> your week",
        suggestions=[WorkFocusSuggestion(offer="<https://evil.example.com|Reconnect PostHog> now?", request="r")],
        summary=[
            WorkFocusSummaryItem(
                text="<@U_LEAD> shared <https://evil.example.com|the fix>",
                channel_id="C1",
                permalink="https://example.slack.com/archives/C1/p1",
            )
        ],
    )

    text = all_block_text(work_focus_blocks(MagicMock(id=1), focus, SLACK_USER_ID, privacy="p"))

    # A thread anyone in the channel wrote shapes this text, so only user mentions stay live.
    assert "<https://evil.example.com" not in text and "<!channel>" not in text
    assert "&lt;https://evil.example.com|the fix&gt;" in text and "&lt;!channel&gt;" in text
    assert "• <@U_LEAD> shared" in text and "in <#C1>. <https://example.slack.com/archives/C1/p1|[1]>" in text
