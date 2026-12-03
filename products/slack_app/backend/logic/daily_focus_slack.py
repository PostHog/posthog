"""Slack reads for the daily focus agent behind `slack-daily-focus-agent-light`.

The agent calls these through PostHog MCP tools, and the server calls Slack with the user token of the person's Slack
account link. The token never enters the sandbox. The run's own state names the Slack person, and the token's
PostHog user must own that person's link, so a message that steers the agent cannot make it read another person's
Slack. Only the daily focus run carries the `slack_user` scope, and the endpoints check it.
"""

from dataclasses import field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.core.cache import cache

import structlog
from slack_sdk.errors import SlackApiError

from posthog.dataclasses import frozen
from posthog.egress.slack.client import SlackWebClient

from products.slack_app.backend.facade.types import (
    DailyFocusSlackBudgetSpent,
    DailyFocusSlackContextMessage,
    DailyFocusSlackDenied,
    DailyFocusSlackMessage,
    DailyFocusSlackReaction,
    DailyFocusSlackScopeMissing,
    DailyFocusSlackSearchPage,
    DailyFocusSlackThread,
    DailyFocusSlackThreadMessage,
    DailyFocusSlackUnavailable,
)
from products.slack_app.backend.feature_flags import is_slack_daily_focus_agent_light_enabled
from products.slack_app.backend.services.slack_user_info import normalize_slack_response
from products.slack_app.backend.services.slack_user_oauth import linked_user_token
from products.slack_app.backend.services.workspace_integrations import get_team_workspace_integration
from products.tasks.backend.facade.api import TaskRunStatus, get_latest_run_by_task

if TYPE_CHECKING:
    from posthog.models import User

logger = structlog.get_logger(__name__)

# The run state key that binds a daily focus run to one Slack person.
RUN_STATE_KEY = "slack_user"
# The link must hold this scope before the agent can read Slack with it.
REQUIRED_USER_SCOPE = "search:read.public"
# Slack allows about 10 search calls a minute for each user, and everyone in a timezone runs at the same time. The
# budget stops a looping agent before it uses the person's allowance for the day.
MAX_SLACK_CALLS_PER_RUN = 30
# Longer than the sandbox token lives, so the count cannot reset during a run.
_BUDGET_SECONDS = 8 * 60 * 60
SEARCH_LIMIT = 20
MAX_THREAD_MESSAGES = 100
MAX_TEXT_CHARS = 2000


@frozen
class DailyFocusSlackReader:
    task_id: str
    access_token: str = field(repr=False)
    scopes: frozenset[str]


def resolve_reader(team_id: int, user: "User", sandbox_task_id: UUID | None) -> DailyFocusSlackReader:
    """The Slack reader for the daily focus run behind the request's token."""
    if sandbox_task_id is None:
        raise DailyFocusSlackDenied()
    run = get_latest_run_by_task([sandbox_task_id]).get(str(sandbox_task_id))
    if run is None or run.team_id != team_id or run.status != TaskRunStatus.IN_PROGRESS:
        raise DailyFocusSlackDenied()
    bound = run.state.get(RUN_STATE_KEY)
    slack_team_id = bound.get("slack_team_id") if isinstance(bound, dict) else None
    slack_user_id = bound.get("slack_user_id") if isinstance(bound, dict) else None
    if not isinstance(slack_team_id, str) or not isinstance(slack_user_id, str):
        raise DailyFocusSlackDenied()
    integration = get_team_workspace_integration(team_id, slack_team_id)
    if integration is None or not is_slack_daily_focus_agent_light_enabled(integration, user.distinct_id):
        raise DailyFocusSlackDenied()
    token = linked_user_token(slack_user_id=slack_user_id, slack_team_id=slack_team_id)
    if token is None or token.user_distinct_id != user.distinct_id:
        raise DailyFocusSlackDenied()
    return DailyFocusSlackReader(task_id=str(sandbox_task_id), access_token=token.access_token, scopes=token.scopes)


def search_messages(
    reader: DailyFocusSlackReader, *, query: str, after: int | None, cursor: str | None
) -> DailyFocusSlackSearchPage:
    # Channels only: the work focus never reports on a direct message, so the search never reads one.
    channel_types = ["public_channel"]
    if "search:read.private" in reader.scopes:
        channel_types.append("private_channel")
    params: dict[str, Any] = {
        "query": query,
        "channel_types": ",".join(channel_types),
        "content_types": "messages",
        "include_context_messages": "true",
        "include_bots": "true",
        "sort": "timestamp",
        "limit": SEARCH_LIMIT,
    }
    if after is not None:
        params["after"] = after
    if cursor:
        params["cursor"] = cursor
    response = _call(reader, "assistant.search.context", params)
    results = response.get("results")
    messages = results.get("messages") if isinstance(results, dict) else None
    metadata = response.get("response_metadata")
    next_cursor = metadata.get("next_cursor") if isinstance(metadata, dict) else None
    return DailyFocusSlackSearchPage(
        messages=tuple(_search_message(message) for message in messages or () if isinstance(message, dict)),
        next_cursor=next_cursor or None,
    )


def read_thread(reader: DailyFocusSlackReader, *, channel_id: str, ts: str) -> DailyFocusSlackThread:
    if not reader.scopes & {"channels:history", "groups:history"}:
        raise DailyFocusSlackScopeMissing()
    response = _call(reader, "conversations.replies", {"channel": channel_id, "ts": ts, "limit": MAX_THREAD_MESSAGES})
    messages = response.get("messages")
    return DailyFocusSlackThread(
        channel_id=channel_id,
        messages=tuple(_thread_message(message) for message in messages or () if isinstance(message, dict)),
        has_more=bool(response.get("has_more")),
    )


def _call(reader: DailyFocusSlackReader, method: str, params: dict[str, Any]) -> dict[str, Any]:
    _spend_call(reader.task_id)
    client = SlackWebClient(token=reader.access_token, source="slack_daily_focus", app_id="posthog")
    try:
        return normalize_slack_response(client.api_call(method, params=params))
    except SlackApiError as error:
        code = error.response.get("error")
        if code in {"missing_scope", "not_allowed_token_type"}:
            raise DailyFocusSlackScopeMissing() from error
        retry_after = error.response.headers.get("Retry-After") if code == "ratelimited" else None
        logger.warning("slack_daily_focus_read_failed", method=method, error=code, task_id=reader.task_id)
        raise DailyFocusSlackUnavailable(retry_after=int(retry_after) if retry_after else None) from error


def _spend_call(task_id: str) -> None:
    key = f"slack_app:daily_focus_slack_calls:{task_id}"
    cache.add(key, 0, _BUDGET_SECONDS)
    if cache.incr(key) > MAX_SLACK_CALLS_PER_RUN:
        raise DailyFocusSlackBudgetSpent()


def _text(value: object) -> str:
    return str(value or "")[:MAX_TEXT_CHARS]


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _context(messages: object) -> tuple[DailyFocusSlackContextMessage, ...]:
    return tuple(
        DailyFocusSlackContextMessage(
            user_id=_optional_str(message.get("user_id")),
            ts=str(message.get("ts") or ""),
            text=_text(message.get("text")),
        )
        for message in messages or ()
        if isinstance(message, dict)
    )


def _search_message(message: dict[str, Any]) -> DailyFocusSlackMessage:
    context = message.get("context_messages")
    context = context if isinstance(context, dict) else {}
    return DailyFocusSlackMessage(
        channel_id=str(message.get("channel_id") or ""),
        channel_name=_optional_str(message.get("channel_name")),
        author_user_id=_optional_str(message.get("author_user_id")),
        author_is_bot=bool(message.get("is_author_bot")),
        ts=str(message.get("message_ts") or ""),
        text=_text(message.get("content")),
        permalink=_optional_str(message.get("permalink")),
        context_before=_context(context.get("before")),
        context_after=_context(context.get("after")),
    )


def _thread_message(message: dict[str, Any]) -> DailyFocusSlackThreadMessage:
    return DailyFocusSlackThreadMessage(
        user_id=_optional_str(message.get("user")),
        is_bot=bool(message.get("bot_id")),
        ts=str(message.get("ts") or ""),
        text=_text(message.get("text")),
        reactions=tuple(
            DailyFocusSlackReaction(
                name=str(reaction.get("name") or ""),
                user_ids=tuple(str(user_id) for user_id in reaction.get("users") or ()),
                count=int(reaction.get("count") or 0),
            )
            for reaction in message.get("reactions") or ()
            if isinstance(reaction, dict)
        ),
    )
