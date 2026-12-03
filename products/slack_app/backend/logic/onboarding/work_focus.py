"""The work focus DM: what PostHog can do for the person and what moved in their channels. The agent in
`daily_focus_agent` writes it from the person's Slack. It goes out once after the person links their account, then
every workday at the time they pick."""

import re
import json
import asyncio
from dataclasses import field
from datetime import datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

import structlog
from slack_sdk.errors import SlackApiError

from posthog.dataclasses import frozen
from posthog.models.integration import SlackIntegration
from posthog.slack.formatting import escape_slack_mrkdwn

from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.logic.daily_focus import (
    claim_daily_focus_rerun,
    daily_focus_footer_block,
    mark_daily_focus_sending,
    person_zone,
    previous_run_before,
    reschedule_daily_focus,
    resolve_daily_focus,
    turn_on_daily_focus,
)
from products.slack_app.backend.logic.onboarding.actions import WORK_FOCUS_START_ACTION_ID, WORK_FOCUS_TASK_ACTION_ID
from products.slack_app.backend.logic.onboarding.checks import has_ai_approval, out_of_ai_credits
from products.slack_app.backend.logic.onboarding.step import OnboardingContext, read_action_value
from products.slack_app.backend.services.slack_messages import context_block, section_block
from products.slack_app.backend.services.slack_settings import OnboardingState, resolve_onboarding, update_onboarding
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration

logger = structlog.get_logger(__name__)

# pinned: analytics event names, renaming breaks dashboards
SUGGESTIONS_SENT_EVENT = "slack app work focus suggestions sent"
SUGGESTION_CLICKED_EVENT = "slack app work focus suggestion clicked"
SUGGESTION_STARTED_EVENT = "slack app work focus suggestion started"
WORK_FOCUS_SUGGESTION_BLOCK_PREFIX = "work_focus_suggestion_"

WorkFocusFlow = Literal["slack_app_onboarding", "slack_app_daily_focus"]
# pinned: analytics property values, renaming breaks dashboards
_FLOW_MODES: dict[WorkFocusFlow, str] = {"slack_app_onboarding": "onboarding", "slack_app_daily_focus": "daily"}
# The onboarding claim before the agent runs. A claim the agent never resolves stays open, so a later trigger starts
# the agent again, while the outcome stored before the send keeps the DM to one.
AGENT_STARTED = "agent_started"

MAX_SUGGESTIONS = 3
MAX_SUMMARY_CHARS = 120
MAX_INTRO_CHARS = 140
MAX_OFFER_CHARS = 110
MAX_REQUEST_CHARS = 500


@frozen
class WorkFocusSuggestion:
    offer: str
    request: str
    source_permalink: str | None = None
    source_author_id: str | None = None
    source_channel_name: str | None = None


@frozen
class WorkFocusSummaryItem:
    text: str
    channel_id: str
    permalink: str | None
    section: Literal["for_you", "news"] | None = None


@frozen
class WorkFocus:
    intro: str
    suggestions: list[WorkFocusSuggestion]
    summary: list[WorkFocusSummaryItem] = field(default_factory=list)


def find_and_send_work_focus(integration: WorkspaceIntegration, slack_user_id: str) -> str:
    """Starts the agent for the work focus after the account link. The stored outcome keeps it to one run per
    person, and the agent stores its own outcome when it ends."""
    slack_workspace_id = integration.integration_id
    state = resolve_onboarding(slack_workspace_id, slack_user_id)
    if _work_focus_done(state):
        return "already_done"
    # Imported here because the agent module builds on this one.
    from products.slack_app.backend.logic.onboarding.daily_focus_agent import (  # noqa: PLC0415
        agent_owner_id,
        start_work_focus_agent,
    )

    # Not stored, so a later trigger can still run it once the flag is on for the person and their Slack MCP works.
    if agent_owner_id(integration, slack_user_id) is None:
        return "agent_unavailable"
    # Not stored either, so the work focus can still run once the person can reach the project, and the organization
    # allows AI data processing and has credits.
    if blocked := blocked_reason(integration, slack_user_id):
        return blocked
    # Stored before the start, so the agent run always finds its claim, also when it starts before this returns.
    if state is None or state.work_focus_outcome != AGENT_STARTED:
        update_onboarding(slack_workspace_id, slack_user_id, work_focus_outcome=AGENT_STARTED)
    start_work_focus_agent(integration, slack_user_id)
    return AGENT_STARTED


def find_and_send_daily_focus(
    integration: WorkspaceIntegration, slack_user_id: str, *, since: datetime, run_at: datetime
) -> str:
    """Starts the agent for one workday's work focus, from the messages sent after ``since``, for the run the sweep
    claimed at ``run_at``. The free checks come first, so a run that cannot send starts no sandbox."""
    daily = resolve_daily_focus(integration.integration_id, slack_user_id)
    if not daily.enabled:
        return "turned_off"
    # A retry that a later sweep overtook: that sweep's run sends its own day.
    if daily.last_run_at != run_at:
        return "superseded"
    if daily.already_sent:
        return "already_sent"
    # Imported here because the agent module builds on this one.
    from products.slack_app.backend.logic.onboarding.daily_focus_agent import (  # noqa: PLC0415
        agent_owner_id,
        start_daily_focus_agent,
    )

    if agent_owner_id(integration, slack_user_id) is None:
        return "agent_unavailable"
    # A task started from the DM reads its thread with the bot, so suggestions need the bot's DM scope.
    if SlackIntegration(integration).missing_scopes(frozenset({"im:history"})):
        return "missing_bot_scope"
    if blocked := blocked_reason(integration, slack_user_id):
        return blocked
    zone = person_zone(integration, slack_user_id)
    reschedule_daily_focus(integration, slack_user_id, zone)
    # The agent runs in its own workflow, because it takes minutes and this activity has two.
    start_daily_focus_agent(integration, slack_user_id, since=since, run_at=run_at)
    return AGENT_STARTED


def rerun_daily_focus(integration: WorkspaceIntegration, slack_user_id: str) -> str:
    """Starts the agent for a daily work focus now, outside the schedule, with the checks of a scheduled run. The new
    run supersedes a scheduled run that has not sent yet."""
    from products.slack_app.backend.logic.onboarding.daily_focus_agent import (  # noqa: PLC0415
        agent_owner_id,
        start_daily_focus_agent,
    )

    if agent_owner_id(integration, slack_user_id) is None:
        return "agent_unavailable"
    if SlackIntegration(integration).missing_scopes(frozenset({"im:history"})):
        return "missing_bot_scope"
    if blocked := blocked_reason(integration, slack_user_id):
        return blocked
    claimed = claim_daily_focus_rerun(integration, slack_user_id, person_zone(integration, slack_user_id))
    if claimed is None:
        return "turned_off"
    since, run_at = claimed
    start_daily_focus_agent(integration, slack_user_id, since=since, run_at=run_at)
    return AGENT_STARTED


def send_onboarding_focus(
    integration: WorkspaceIntegration, slack_user_id: str, focus: WorkFocus, *, since: datetime, zone: ZoneInfo
) -> str:
    """The agent's first work focus, with the daily work focus footer."""
    # Turned on before the quiet outcome returns and before the DM, so a retry after a failed write still finds it on.
    footer = _daily_focus_footer(integration, slack_user_id)
    if not focus.summary and not focus.suggestions:
        return "nothing_actionable"
    blocks = work_focus_blocks(integration, focus, slack_user_id, privacy=_privacy_line(since, zone))
    if footer is not None:
        blocks.append(footer)
    _ready_to_send(integration, slack_user_id)
    return _post(integration, slack_user_id, focus, blocks, flow="slack_app_onboarding")


def send_daily_focus(
    integration: WorkspaceIntegration,
    slack_user_id: str,
    focus: WorkFocus,
    *,
    at: time,
    zone: ZoneInfo,
    run_at: datetime,
    since: datetime,
) -> str:
    """The agent's work focus for one workday. A quiet day sends nothing."""
    if not focus.summary and not focus.suggestions:
        return "nothing_actionable"
    blocks = [
        *work_focus_blocks(integration, focus, slack_user_id, privacy=_privacy_line(since, zone)),
        daily_focus_footer_block(integration, at, zone, first=False),
    ]
    # Claimed before the DM goes out. When Slack takes the DM but the response times out, the retry sends nothing.
    if not mark_daily_focus_sending(integration, slack_user_id, run_at):
        return "already_sent"
    return _post(integration, slack_user_id, focus, blocks, flow="slack_app_daily_focus")


def _work_focus_done(state: OnboardingState | None) -> bool:
    return state is not None and bool(state.work_focus_at) and state.work_focus_outcome != AGENT_STARTED


def blocked_reason(integration: WorkspaceIntegration, slack_user_id: str) -> str | None:
    """Why a work focus must not spend the project's AI credits now, or None. An organization member can link their
    Slack account without access to this project, and a Slack link outlives an organization membership."""
    if not OnboardingContext(integration=integration, slack_user_id=slack_user_id).has_project_access:
        return "no_project_access"
    if not has_ai_approval(integration.team_id):
        return "no_ai_consent"
    if out_of_ai_credits(integration.team_id):
        return "out_of_ai_credits"
    return None


def _ready_to_send(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    # Stored before the DM goes out. When Slack takes the DM but the response times out, the retry sees this and
    # sends nothing, because a second DM would carry a second set of buttons.
    update_onboarding(integration.integration_id, slack_user_id, work_focus_outcome="sending")


def _daily_focus_footer(integration: WorkspaceIntegration, slack_user_id: str) -> dict | None:
    """The onboarding turns the daily work focus on, unless the person already chose. The footer shows while it is
    on."""
    daily = resolve_daily_focus(integration.integration_id, slack_user_id)
    if daily.enabled is None:
        zone = turn_on_daily_focus(integration, slack_user_id, source="onboarding")
    elif daily.enabled:
        zone = person_zone(integration, slack_user_id)
    else:
        return None
    return daily_focus_footer_block(integration, daily.at, zone, first=True)


def _post(
    integration: WorkspaceIntegration, slack_user_id: str, focus: WorkFocus, blocks: list[dict], *, flow: WorkFocusFlow
) -> str:
    try:
        SlackIntegration(integration).client.chat_postMessage(
            channel=slack_user_id,
            text=_safe_mrkdwn(focus.intro),
            blocks=blocks,
            unfurl_links=False,
            unfurl_media=False,
        )
    except SlackApiError:
        logger.warning("slack_app_work_focus_post_failed", exc_info=True)
        return "post_failed"
    capture_slack_event(
        integration,
        SUGGESTIONS_SENT_EVENT,
        slack_user_id=slack_user_id,
        suggestion_count=len(focus.suggestions),
        summary_count=len(focus.summary),
        mode=_FLOW_MODES[flow],
        engine="agent",
    )
    return "sent"


def _since_label(since: datetime, zone: ZoneInfo) -> str:
    since_day = since.astimezone(zone).date()
    today = timezone.now().astimezone(zone).date()
    return "yesterday" if since_day == today - timedelta(days=1) else since_day.strftime("%A")


def _privacy_line(since: datetime, zone: ZoneInfo) -> str:
    # A task run keeps its transcript, so this DM does not say that nothing was kept.
    return f"I read your Slack since {_since_label(since, zone)} with your access. Each one starts its own thread."


def previous_workday(zone: ZoneInfo) -> datetime:
    """The same time on the previous workday in ``zone``, so a Monday run reads back to Friday."""
    now = timezone.now()
    return previous_run_before(now, zone, now.astimezone(zone).time())


def source_line(suggestion: WorkFocusSuggestion, slack_user_id: str) -> str | None:
    """A link to the message a suggestion came from. The author shows as a mention, so Slack renders the name and
    PostHog keeps none."""
    if not suggestion.source_permalink:
        return None
    where = f" in #{suggestion.source_channel_name}" if suggestion.source_channel_name else ""
    if suggestion.source_author_id == slack_user_id:
        return f"<{suggestion.source_permalink}|Your message>{where}"
    with_author = f" with <@{suggestion.source_author_id}>" if suggestion.source_author_id else ""
    return f"<{suggestion.source_permalink}|Here's the thread>{with_author}{where}"


_USER_MENTION = re.compile(r"(<@[UW][A-Z0-9_]+>)")


def _safe_mrkdwn(text: str) -> str:
    """The agent reads whole Slack threads, so anyone in those channels can shape what it writes. Only user mentions
    stay live; every other `<…>` is escaped, so a DM from the app cannot carry a disguised link or a broadcast."""
    return "".join(
        part if _USER_MENTION.fullmatch(part) else escape_slack_mrkdwn(part) for part in _USER_MENTION.split(text)
    )


SUMMARY_SECTION_HEADINGS = {"for_you": "For you", "news": "In your channels"}


def work_focus_blocks(
    integration: WorkspaceIntegration, focus: WorkFocus, slack_user_id: str, *, privacy: str
) -> list[dict]:
    if not focus.summary:
        blocks: list[dict] = [section_block(f"{_safe_mrkdwn(focus.intro)} Here's where I can jump in:")]
    else:
        # Slackbot's own search answers: one line per finding, the channel after it, a small numbered link to the thread.
        lines: list[str] = []
        heading: str | None = None
        for number, item in enumerate(focus.summary, start=1):
            if item.section is not None and SUMMARY_SECTION_HEADINGS[item.section] != heading:
                heading = SUMMARY_SECTION_HEADINGS[item.section]
                lines.append(f"*{heading}*")
            lines.append(
                f"• {_safe_mrkdwn(item.text.rstrip('.'))} in <#{item.channel_id}>."
                + (f" <{item.permalink}|[{number}]>" if item.permalink else "")
            )
        blocks = [section_block(_safe_mrkdwn(focus.intro) + "\n" + "\n".join(lines))]
        if focus.suggestions:
            blocks.append(section_block("Here's where I can jump in:"))
    for index, suggestion in enumerate(focus.suggestions):
        # The DM posts with unfurling off, so the link shows no preview. The source line waits for the review thread.
        line = source_line(suggestion, slack_user_id)
        value: dict[str, Any] = {"integration_id": integration.id, "request": suggestion.request}
        if line:
            value["source"] = suggestion.source_permalink
            value["source_line"] = line
        number = len(focus.summary) + index + 1
        link = f" <{suggestion.source_permalink}|[{number}]>" if suggestion.source_permalink else ""
        blocks.append(
            {
                **section_block(f"• {_safe_mrkdwn(suggestion.offer)}{link}"),
                "block_id": f"{WORK_FOCUS_SUGGESTION_BLOCK_PREFIX}{index}",
                "accessory": {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Do it"},
                    "action_id": WORK_FOCUS_TASK_ACTION_ID,
                    # The full request opens in a thread for the person to read before anything runs. Unicode stays as
                    # is, because escaping it can push the value past Slack's 2,000 characters.
                    "value": json.dumps(value, separators=(",", ":"), ensure_ascii=False),
                },
            }
        )
    blocks.append(context_block(privacy))
    return blocks


@frozen
class WorkFocusChoice:
    integration_id: int
    request: str
    source: str | None
    source_line: str | None


def read_work_focus_choice(action: dict[str, Any] | None) -> WorkFocusChoice | None:
    value = read_action_value(action) if action else None
    if not value:
        return None
    integration_id = value.get("integration_id")
    request = str(value.get("request") or "").strip()
    source = value.get("source")
    source = source if isinstance(source, str) and source.startswith("https://") else None
    line = value.get("source_line")
    line = line if source and isinstance(line, str) and len(line) <= 500 else None
    if not isinstance(integration_id, int) or not request:
        return None
    return WorkFocusChoice(integration_id=integration_id, request=request, source=source, source_line=line)


def work_focus_opened_blocks(blocks: list[dict], opened_block_ids: set[str]) -> list[dict]:
    """The DM's blocks with each opened suggestion's button replaced by a note, so the DM never brings one back."""
    marked = []
    for block in blocks:
        if block.get("block_id") in opened_block_ids and block.get("type") == "section" and "accessory" in block:
            text = (block.get("text") or {}).get("text") or ""
            block = {key: value for key, value in block.items() if key != "accessory"}
            block["text"] = {"type": "mrkdwn", "text": f"{text}\nOpened below"}
        marked.append(block)
    return marked


def work_focus_review_blocks(choice: WorkFocusChoice) -> list[dict]:
    """The full request, shown before it runs. The agent writes it from other people's messages too, so the
    person reads what runs under their name before they start it."""
    value = {"integration_id": choice.integration_id, "request": choice.request}
    if choice.source and choice.source_line:
        value |= {"source": choice.source, "source_line": choice.source_line}
    blocks: list[dict] = [section_block(f"*Here's what I'd ask*\n{choice.request}")]
    if choice.source_line:
        blocks.append(context_block(choice.source_line))
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Start"},
                    "style": "primary",
                    "action_id": WORK_FOCUS_START_ACTION_ID,
                    "value": json.dumps(value, separators=(",", ":"), ensure_ascii=False),
                }
            ],
        }
    )
    return blocks


def work_focus_started_blocks(blocks: list[dict]) -> list[dict]:
    return [block for block in blocks if block.get("type") != "actions"] + [context_block("✅ Started")]


def start_work_focus(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    """Starts the work focus when the agent can run for the person and their organization allows AI data processing.
    Never raises, so a failed start never fails the account link or a click."""
    try:
        if _work_focus_done(resolve_onboarding(integration.integration_id, slack_user_id)):
            return
        # Imported here because the agent module builds on this one.
        from products.slack_app.backend.logic.onboarding.daily_focus_agent import agent_owner_id  # noqa: PLC0415

        if agent_owner_id(integration, slack_user_id) is None or not has_ai_approval(integration.team_id):
            return
        # A task started from the DM reads its thread with the bot, so suggestions need the bot's DM scope.
        if SlackIntegration(integration).missing_scopes(frozenset({"im:history"})):
            return
        _start_workflow(integration, slack_user_id)
    except Exception:
        logger.warning("slack_app_work_focus_start_failed", slack_user_id=slack_user_id, exc_info=True)


def _start_workflow(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    # Deferred so temporalio stays off the import path of the link view.
    from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy  # noqa: PLC0415

    from posthog.temporal.common.client import sync_connect  # noqa: PLC0415

    from products.slack_app.backend.temporal.slack_app_work_focus import (  # noqa: PLC0415
        SlackAppWorkFocusWorkflow,
        slack_app_work_focus_workflow_id,
    )
    from products.slack_app.backend.temporal.types import SlackAppWorkFocusInputs  # noqa: PLC0415

    client = sync_connect()
    asyncio.run(
        client.start_workflow(
            SlackAppWorkFocusWorkflow.run,
            SlackAppWorkFocusInputs(
                integration_id=integration.id,
                slack_team_id=integration.integration_id,
                slack_user_id=slack_user_id,
            ),
            id=slack_app_work_focus_workflow_id(integration.integration_id, slack_user_id),
            task_queue=settings.TASKS_TASK_QUEUE,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            # The stored outcome is what keeps the work focus to one run, so a cleared outcome can run again.
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        )
    )
