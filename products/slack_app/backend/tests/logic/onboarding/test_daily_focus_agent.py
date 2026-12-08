from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
import time_machine
from unittest.mock import AsyncMock, MagicMock, patch

from slack_sdk.errors import SlackApiError

from posthog.models.integration import Integration

from products.slack_app.backend.logic.daily_focus import DAILY_FOCUS_OFF_ACTION_ID, resolve_daily_focus
from products.slack_app.backend.logic.onboarding.daily_focus_agent import (
    AgentSuggestion,
    AgentSummaryItem,
    DailyFocusAgentOutput,
    agent_owner_id,
    run_daily_focus_agent,
    run_work_focus_agent,
    to_work_focus,
)
from products.slack_app.backend.logic.onboarding.work_focus import (
    WorkFocus,
    WorkFocusSuggestion,
    WorkFocusSummaryItem,
    find_and_send_daily_focus,
    work_focus_blocks,
)
from products.slack_app.backend.models import SlackDailyFocus, SlackUserProfileCache
from products.slack_app.backend.services.slack_settings import resolve_onboarding, update_onboarding
from products.slack_app.backend.services.workspace_integrations import (
    WorkspaceIntegration,
    require_workspace_integration,
)
from products.slack_app.backend.tests.conftest import SLACK_TEAM_ID, SLACK_USER_ACCESS_TOKEN, SLACK_USER_ID
from products.slack_app.backend.tests.helpers import action_ids, all_block_text
from products.tasks.backend.facade.profiles import GithubAccess

AGENT = "products.slack_app.backend.logic.onboarding.daily_focus_agent"
WORK_FOCUS = "products.slack_app.backend.logic.onboarding.work_focus"
THREADS = "products.slack_app.backend.logic.onboarding.daily_focus_threads"
SINCE = datetime(2026, 11, 6, 8, 0, tzinfo=UTC)
RUN_AT = datetime(2026, 11, 9, 8, 0, tzinfo=UTC)
PRAGUE = ZoneInfo("Europe/Prague")
HOST = "example.slack.com"
LINK = f"https://{HOST}/archives/C1/p1"


def _install(team) -> WorkspaceIntegration:
    row = Integration.objects.create(
        team=team,
        kind="slack",
        integration_id=SLACK_TEAM_ID,
        config={"scope": "chat:write,im:history"},
        sensitive_config={"access_token": "[REDACTED]"},
    )
    return require_workspace_integration(row.id, SLACK_TEAM_ID)


def _turn_on_daily(integration: WorkspaceIntegration) -> None:
    SlackDailyFocus.objects.for_team(integration.team_id).create(
        team_id=integration.team_id,
        slack_workspace_id=SLACK_TEAM_ID,
        slack_user_id=SLACK_USER_ID,
        integration_id=integration.id,
        last_run_at=RUN_AT,
        next_run_at=datetime(2026, 11, 10, 8, 0, tzinfo=UTC),
    )
    SlackUserProfileCache.objects.create(
        integration_id=integration.id,
        slack_user_id=SLACK_USER_ID,
        tz="Europe/Prague",
        refreshed_at=datetime(2026, 11, 9, 8, 30, tzinfo=UTC),
    )


def _offer(
    n: int,
    author: str = "U_ANA",
    resolved: bool = False,
    has_reaction: bool = False,
    link: str = LINK,
    channel: str | None = None,
) -> AgentSuggestion:
    return AgentSuggestion(
        offer=f"Offer {n}. Want me to look?",
        request=f"Look into {n}.",
        source_permalink=link,
        source_author_id=author,
        source_channel_name=channel,
        resolved=resolved,
        has_reaction=has_reaction,
    )


def _item(
    text: str,
    kind: str = "news",
    channel_id: str = "C1",
    permalink: str | None = LINK,
    resolved: bool = False,
    seen: bool = False,
) -> AgentSummaryItem:
    return AgentSummaryItem(
        text=text,
        kind=kind,
        channel_id=channel_id,
        permalink=permalink,
        resolved=resolved,
        seen_by_person=seen,
    )


def test_the_agent_answer_keeps_only_what_is_new_to_the_person() -> None:
    output = DailyFocusAgentOutput(
        intro="👀 A busy day.",
        summary=[
            # News comes first in the answer, but what is for the person still leads the DM.
            *(_item(f"<@U_BEN> launched {n}") for n in range(4)),
            _item("<@U_ANA> asked you about the pricing page", kind="for_you", permalink="https://evil.example/x"),
            _item("<@U_BEN> linked elsewhere", kind="for_you", permalink="https://other.slack.com/archives/C1/p1"),
            _item("<@U_ANA> spoofed a channel", kind="for_you", channel_id="C1> <https://evil.example|Sign in> <#C1"),
            _item("<@U_ANA> pinged you about trial length", kind="for_you", seen=True),
            _item("<@U_BEN> fixed the export, merged", kind="for_you", resolved=True),
            _item("a DM is not a channel", kind="for_you", channel_id="D1"),
            _item("  ", kind="for_you"),
            *(_item(f"<@U_ANA> asked you {n}", kind="for_you") for n in range(3)),
        ],
        suggestions=[
            _offer(0, author=SLACK_USER_ID),
            _offer(8, resolved=True),
            _offer(9, has_reaction=True),
            _offer(1, link=f"{LINK}> <https://evil.example|Sign in>", channel="growth"),
            _offer(2, link="https://slack.com.evil.example/archives/C1/p1", author="U1> <https://evil.example|x>"),
            _offer(3, link="https://u:p@example.slack.com/archives/C1/p1", channel="x> <https://evil.example|x>"),
            *(_offer(n) for n in range(4, 6)),
        ],
    )

    focus = to_work_focus(output, SLACK_USER_ID, workspace_host=HOST)

    assert [(item.section, item.text) for item in focus.summary] == [
        ("for_you", "<@U_ANA> asked you about the pricing page"),
        ("for_you", "<@U_BEN> linked elsewhere"),
        ("for_you", "<@U_ANA> asked you 0"),
        ("news", "<@U_BEN> launched 0"),
        ("news", "<@U_BEN> launched 1"),
        ("news", "<@U_BEN> launched 2"),
    ]
    # A link off Slack, or to a thread in another workspace, never renders as a link.
    assert [item.permalink for item in focus.summary[:3]] == [None, None, LINK]
    # Work someone already reacted to, resolved work and the person's own message never become offers. What a
    # message could smuggle into the DM's mrkdwn through a link, an author or a channel name is dropped.
    assert [(s.offer, s.source_permalink, s.source_author_id, s.source_channel_name) for s in focus.suggestions] == [
        ("Offer 1. Want me to look?", None, "U_ANA", "growth"),
        ("Offer 2. Want me to look?", None, None, None),
        ("Offer 3. Want me to look?", None, "U_ANA", None),
    ]


def test_a_labeled_mention_in_the_agent_answer_renders_as_a_live_mention() -> None:
    # The Slack MCP shows people as `<@U…|name>`, and the agent copies that form into its answer.
    output = DailyFocusAgentOutput(
        intro="👋 Hi <@U0ANA|Ana Smith>.",
        summary=[_item("<@U0ANA|Ana Smith> asked you about the pricing page", kind="for_you")],
        suggestions=[
            AgentSuggestion(
                offer="Want me to answer <@U0BEN|ben>?",
                request="Answer it.",
                source_permalink=LINK,
                source_author_id="U0BEN",
                resolved=False,
                has_reaction=False,
            )
        ],
    )

    shown = all_block_text(
        work_focus_blocks(
            MagicMock(id=1), to_work_focus(output, SLACK_USER_ID, workspace_host=HOST), SLACK_USER_ID, privacy="p"
        )
    )

    assert "<@U0ANA> asked you about the pricing page" in shown
    assert "Hi <@U0ANA>." in shown and "Want me to answer <@U0BEN>?" in shown
    assert "&lt;@" not in shown and "|Ana Smith" not in shown


def test_the_dm_shows_its_summary_in_two_sections_and_numbers_the_offers_after_them() -> None:
    focus = WorkFocus(
        intro="👀 Hi.",
        suggestions=[WorkFocusSuggestion(offer="Want me to look?", request="Look.", source_permalink=LINK)],
        summary=[
            WorkFocusSummaryItem(text="<@U_ANA> asked you", channel_id="C1", permalink=LINK, section="for_you"),
            WorkFocusSummaryItem(text="<@U_BEN> launched", channel_id="C1", permalink=LINK, section="news"),
        ],
    )

    blocks = work_focus_blocks(MagicMock(id=1), focus, SLACK_USER_ID, privacy="p")

    assert blocks[0]["text"]["text"].split("\n")[1:] == [
        "*For you*",
        f"• <@U_ANA> asked you in <#C1>. <{LINK}|[1]>",
        "*In your channels*",
        f"• <@U_BEN> launched in <#C1>. <{LINK}|[2]>",
    ]
    # The offers continue the numbering, so every link in the DM has its own number.
    assert f"Want me to look? <{LINK}|[3]>" in all_block_text(blocks)


# DeepSeek V4 Flash stays reserved for other products, so the slack_app pin refuses it.
@pytest.mark.parametrize("model, kept", [("deepseek-ai/deepseek-v4-flash-0731", False), ("claude-haiku-4-5", True)])
@pytest.mark.django_db
def test_a_model_the_gateway_refuses_sends_no_work_focus(model, kept, org_team_user, link_user) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    link_user(user, user_scopes="users:read")

    with (
        patch(f"{AGENT}.AGENT_MODEL", model),
        patch(f"{AGENT}.is_slack_app_daily_focus_enabled", return_value=True),
        patch(f"{AGENT}.slack_mcp_installation_id", return_value="slack-installation") as mcp,
    ):
        owner = agent_owner_id(integration, SLACK_USER_ID)

    # Otherwise the run starts on the default model without a word, at many times the cost.
    assert owner == (user.id if kept else None)
    if kept:
        assert mcp.call_args.kwargs == {"slack_team_id": SLACK_TEAM_ID, "slack_user_id": SLACK_USER_ID}


@pytest.mark.django_db
def test_a_daily_run_hands_the_person_to_the_agent_workflow(org_team_user, link_user) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    link_user(user, user_scopes="users:read")
    _turn_on_daily(integration)
    # The sweep scheduled Tuesday's run with the cached profile, which has no timezone yet.
    SlackUserProfileCache.objects.update(tz="")

    with (
        patch(f"{WORK_FOCUS}.SlackIntegration") as bot,
        patch("products.slack_app.backend.logic.daily_focus.SlackIntegration") as profile,
        patch(f"{AGENT}.agent_owner_id", return_value=user.id),
        # The Temporal client is the boundary: the workflow it starts is what the run hands over.
        patch(f"{AGENT}.start_daily_focus_agent") as started,
        time_machine.travel(datetime(2026, 11, 9, 9, 0, tzinfo=UTC), tick=False),
    ):
        bot.return_value.missing_scopes.return_value = frozenset()
        profile.return_value.client.users_info.return_value = {"ok": True, "user": {"tz": "America/New_York"}}
        outcome = find_and_send_daily_focus(integration, SLACK_USER_ID, since=SINCE, run_at=RUN_AT)

    assert outcome == "agent_started"
    assert started.call_args.kwargs == {"since": SINCE, "run_at": RUN_AT}
    # The run fetched the timezone again, so Tuesday's run moves to 09:00 in New York.
    assert SlackDailyFocus.objects.unscoped().get().next_run_at == datetime(2026, 11, 10, 14, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "answer, expected, posthog_context",
    [
        (DailyFocusAgentOutput(intro="👀 Release day.", suggestions=[_offer(1)]), "sent", True),
        (DailyFocusAgentOutput(intro="👀 Quiet."), "nothing_actionable", False),
        (
            DailyFocusAgentOutput(slack_unavailable="not_authorized", intro="👀 Release day.", suggestions=[_offer(1)]),
            "slack_unavailable",
            False,
        ),
    ],
    ids=["sends once", "quiet day", "slack refused the reads"],
)
@pytest.mark.django_db
def test_the_agent_run_sends_one_dm_and_mounts_only_the_slack_mcp(
    answer, expected, posthog_context, org_team_user, link_user
) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    link_user(user, user_scopes="users:read")
    _turn_on_daily(integration)
    session = MagicMock(end=AsyncMock())

    with (
        patch(f"{AGENT}.agent_owner_id", return_value=user.id),
        patch(f"{AGENT}.slack_mcp_installation_id", return_value="slack-installation"),
        patch(f"{AGENT}.is_slack_app_daily_focus_posthog_context_enabled", return_value=posthog_context),
        patch(f"{AGENT}.MultiTurnSession.start", new=AsyncMock(return_value=(session, answer))) as start,
        patch(f"{WORK_FOCUS}.SlackIntegration") as bot,
        patch(f"{AGENT}.SlackIntegration") as workspace,
        patch(f"{WORK_FOCUS}.capture_slack_event") as captured,
        time_machine.travel(datetime(2026, 11, 9, 9, 0, tzinfo=UTC), tick=False),
    ):
        workspace.return_value.client.auth_test.return_value = {"url": f"https://{HOST}/"}
        first = run_daily_focus_agent(integration, SLACK_USER_ID, since=SINCE, run_at=RUN_AT, zone=PRAGUE)
        retry = run_daily_focus_agent(integration, SLACK_USER_ID, since=SINCE, run_at=RUN_AT, zone=PRAGUE)

    assert first == expected
    dispatch_state = start.call_args.kwargs["before_task_dispatch"]("run-id")
    # Only the Slack MCP, on a small box, with the owner as the run's Slack actor.
    assert dispatch_state == {
        "config_snapshot": {"connectors": {"mcp_installation_ids": ["slack-installation"]}},
        "sandbox_cpu_cores": 2,
        "sandbox_memory_gb": 4,
        "slack_actor_user_id": user.id,
    }
    context = start.call_args.kwargs["context"]
    # Slack messages steer the run, so it never holds the person's GitHub credential. Without the Slack origin the AI
    # gateway refuses to fund the run.
    assert (context.model, context.github_access, context.interaction_origin) == (
        "zai-org/glm-5.3-flash",
        GithubAccess.NONE,
        "slack",
    )
    # The PostHog reads reach only people the flag is on for, and their token holds only the scopes those reads need.
    assert ("activity-summary-get" in start.call_args.kwargs["prompt"]) == posthog_context
    assert context.posthog_mcp_scopes == (
        ["project:read", "task:read", "feature_flag:read"] if posthog_context else "read_only"
    )
    posts = bot.return_value.client.chat_postMessage.call_args_list
    if expected == "sent":
        assert retry == "already_sent" and start.call_count == 1 and len(posts) == 1
        shown = all_block_text(posts[0].kwargs["blocks"])
        assert "Offer 1. Want me to look?" in shown
        # The link to the thread survives, because it is on the workspace Slack names for this integration.
        assert LINK in shown
        # The run keeps a transcript, so the DM must not promise that nothing was kept.
        assert "with your access" in shown and "kept nothing" not in shown
        assert captured.call_args.kwargs["engine"] == "agent"
    else:
        assert posts == []


@pytest.mark.parametrize(
    "slack, posthog_context, expected, agent_runs",
    [
        ("moved", False, "sent", True),
        ("quiet", False, "nothing_actionable", False),
        ("quiet", True, "sent", True),
        ("refused", False, "slack_unavailable", False),
    ],
    ids=[
        "threads go in the prompt",
        "quiet day starts no agent",
        "quiet day still reads posthog",
        "slack refused the search",
    ],
)
@pytest.mark.django_db
def test_the_light_run_reads_slack_with_the_link_token_and_mounts_no_slack_mcp(
    slack, posthog_context, expected, agent_runs, org_team_user, link_user
) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    link_user(user, user_scopes="search:read.public,users:read")
    _turn_on_daily(integration)
    session = MagicMock(end=AsyncMock())
    # An agent with the threads in its prompt has no Slack tools that can fail, so the field does not stop the DM.
    answer = DailyFocusAgentOutput(slack_unavailable="other", intro="👀 Release day.", suggestions=[_offer(1)])
    hit = {
        "channel_id": "C1",
        "channel_name": "launches",
        "message_ts": "1794000000.000100",
        "author_user_id": "U_ANA",
        "content": "Can someone check the export numbers?",
        "permalink": f"https://{HOST}/archives/C1/p1794000000000100",
    }

    with (
        patch(f"{AGENT}.agent_owner_id", return_value=user.id),
        patch(f"{AGENT}.is_slack_daily_focus_agent_light_enabled", return_value=True),
        patch(f"{AGENT}.slack_mcp_installation_id", return_value=None),
        patch(f"{AGENT}.is_slack_app_daily_focus_posthog_context_enabled", return_value=posthog_context),
        patch(f"{AGENT}.MultiTurnSession.start", new=AsyncMock(return_value=(session, answer))) as start,
        patch(f"{THREADS}.SlackWebClient") as slack_client,
        patch(f"{WORK_FOCUS}.SlackIntegration") as bot,
        patch(f"{AGENT}.SlackIntegration") as workspace,
        patch(f"{WORK_FOCUS}.capture_slack_event"),
        time_machine.travel(datetime(2026, 11, 9, 9, 0, tzinfo=UTC), tick=False),
    ):
        workspace.return_value.client.auth_test.return_value = {"url": f"https://{HOST}/"}
        search = slack_client.return_value.api_call
        if slack == "refused":
            search.side_effect = SlackApiError("refused", {"ok": False, "error": "missing_scope"})
        else:
            search.return_value = {"ok": True, "results": {"messages": [hit] if slack == "moved" else []}}
        outcome = run_daily_focus_agent(integration, SLACK_USER_ID, since=SINCE, run_at=RUN_AT, zone=PRAGUE)

    assert outcome == expected
    # The search runs with the token of the person's own account link, not with the bot's.
    assert slack_client.call_args.kwargs["token"] == SLACK_USER_ACCESS_TOKEN
    assert start.call_count == int(agent_runs)
    if agent_runs:
        run = start.call_args.kwargs
        assert run["before_task_dispatch"]("run-id")["config_snapshot"] == {"connectors": {"mcp_installation_ids": []}}
        assert ("Can someone check the export numbers?" in run["prompt"]) == (slack == "moved")
        assert ("no thread moved" in run["prompt"]) == (slack == "quiet")
        assert "Slack tools fail" not in run["prompt"] and "Slack tools" not in run["json_retry_prompt"]
    if expected != "sent":
        assert bot.return_value.client.chat_postMessage.call_args_list == []


@pytest.mark.parametrize("post_fails", [False, True], ids=["sends once", "send timed out"])
@pytest.mark.django_db
def test_the_first_work_focus_runs_the_agent_and_never_sends_twice(post_fails, org_team_user, link_user) -> None:
    _, team, user = org_team_user
    integration = _install(team)
    link_user(user, user_scopes="users:read")
    SlackUserProfileCache.objects.create(
        integration_id=integration.id,
        slack_user_id=SLACK_USER_ID,
        tz="Europe/Prague",
        refreshed_at=datetime(2026, 11, 9, 8, 30, tzinfo=UTC),
    )
    update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, work_focus_outcome="agent_started")
    session = MagicMock(end=AsyncMock())
    answer = DailyFocusAgentOutput(intro="👀 Release day.", suggestions=[_offer(1)])

    with (
        patch(f"{AGENT}.agent_owner_id", return_value=user.id),
        patch(f"{AGENT}.slack_mcp_installation_id", return_value="slack-installation"),
        patch(f"{AGENT}.MultiTurnSession.start", new=AsyncMock(return_value=(session, answer))) as start,
        patch(f"{WORK_FOCUS}.SlackIntegration") as bot,
        patch(f"{AGENT}.SlackIntegration") as workspace,
        patch(f"{WORK_FOCUS}.capture_slack_event"),
        patch("products.slack_app.backend.logic.daily_focus.capture_slack_event"),
        time_machine.travel(datetime(2026, 11, 9, 9, 0, tzinfo=UTC), tick=False),
    ):
        workspace.return_value.client.auth_test.return_value = {"url": f"https://{HOST}/"}
        if post_fails:
            bot.return_value.client.chat_postMessage.side_effect = TimeoutError()
            with pytest.raises(TimeoutError):
                run_work_focus_agent(integration, SLACK_USER_ID)
        else:
            assert run_work_focus_agent(integration, SLACK_USER_ID) == "sent"
        # A retry after the DM went out, or may have, finds the outcome stored before the send.
        assert run_work_focus_agent(integration, SLACK_USER_ID) == "already_done"

    assert start.call_count == 1
    # A Monday run reads back to Friday, the same time of day.
    assert "Friday 10:00" in start.call_args.kwargs["prompt"]
    posts = bot.return_value.client.chat_postMessage.call_args_list
    assert len(posts) == 1
    blocks = posts[0].kwargs["blocks"]
    assert action_ids(blocks)[-1] == DAILY_FOCUS_OFF_ACTION_ID
    assert resolve_daily_focus(SLACK_TEAM_ID, SLACK_USER_ID).enabled is True
    assert "I read your Slack since Friday with your access" in all_block_text(blocks)
    state = resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID)
    assert state is not None and state.work_focus_outcome == ("sending" if post_fails else "sent")


@pytest.mark.parametrize("runner", ["onboarding", "daily"])
@pytest.mark.django_db
def test_a_queued_run_starts_no_agent_once_consent_is_withdrawn(runner, org_team_user, link_user) -> None:
    org, team, user = org_team_user
    integration = _install(team)
    link_user(user, user_scopes="users:read")
    _turn_on_daily(integration)
    update_onboarding(SLACK_TEAM_ID, SLACK_USER_ID, work_focus_outcome="agent_started")
    # The admin withdrew consent after the run was queued.
    org.is_ai_data_processing_approved = False
    org.save()

    with (
        patch(f"{AGENT}.agent_owner_id", return_value=user.id),
        patch(f"{AGENT}.slack_mcp_installation_id", return_value="slack-installation"),
        patch(f"{AGENT}.MultiTurnSession.start", new=AsyncMock()) as start,
    ):
        if runner == "onboarding":
            outcome = run_work_focus_agent(integration, SLACK_USER_ID)
        else:
            outcome = run_daily_focus_agent(integration, SLACK_USER_ID, since=SINCE, run_at=RUN_AT, zone=PRAGUE)

    assert outcome == "no_ai_consent"
    start.assert_not_called()
    # The onboarding claim stays open, so granting consent again starts the work focus.
    state = resolve_onboarding(SLACK_TEAM_ID, SLACK_USER_ID)
    assert state is not None and state.work_focus_outcome == "agent_started"
