"""Reply buttons that offer to make an answer recurring, as a scheduled report or an alert.

A person who gets a useful number once rarely asks for it again. Early in their use of the app,
an answer that cites an insight gets two extra reply buttons. A click sends the reply to the agent
like any other suggested reply, so the agent creates the subscription or the alert with the tools
it already has. The nudge stops after a click, after ``MAX_SHOWS`` shows, or when the person turns
tips off.

The state lives in ``FeatureTipsState.recurring_nudge`` on the person's settings row.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from django.utils import timezone

import structlog

from posthog.dataclasses import frozen

from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.feature_flags import is_slack_app_recurring_nudge_enabled
from products.slack_app.backend.logic.feature_tips.state import (
    FeatureTipsState,
    RecurringNudgeRecord,
    get_state,
    update_state,
)
from products.slack_app.backend.models import SlackThreadTaskMapping
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration
from products.tasks.backend.facade.reply_suggestions import SuggestedReply

if TYPE_CHECKING:
    from posthog.models.user import User

logger = structlog.get_logger(__name__)

# A person in their first threads with the app is still deciding whether it is useful to them.
MAX_THREADS = 3
MAX_SHOWS = 2
SHOW_INTERVAL = timedelta(hours=24)
# The agent can ask a question before it creates the report, so the conversion can come some turns later.
CONVERSION_WINDOW = timedelta(hours=24)

# Matches an insight tag that the agent wrote and the link that a tag becomes after the Slack rewrite.
# A subscription or an alert needs an insight to watch, so an answer without one gets no nudge.
_RE_INSIGHT = re.compile(r"<insight[\s>]|/insights/[\w-]+")


class RecurringNudgeKind(StrEnum):
    SCHEDULE = "schedule"
    ALERT = "alert"


@frozen
class NudgeReply:
    kind: RecurringNudgeKind
    suggestion: SuggestedReply


NUDGE_REPLIES: dict[RecurringNudgeKind, NudgeReply] = {
    RecurringNudgeKind.SCHEDULE: NudgeReply(
        kind=RecurringNudgeKind.SCHEDULE,
        suggestion=SuggestedReply(
            label="Get this every Monday",
            reply="Send me this here as a scheduled report every Monday at 9:00",
        ),
    ),
    RecurringNudgeKind.ALERT: NudgeReply(
        kind=RecurringNudgeKind.ALERT,
        suggestion=SuggestedReply(
            label="Alert me when this changes",
            reply="Set up an alert that tells me here when this number changes significantly",
        ),
    ),
}


@frozen
class RecurringNudgeRequest:
    integration: WorkspaceIntegration
    slack_user_id: str
    posthog_user: User | None
    session_id: str
    answer_markdown: str


def cites_insight(answer_markdown: str) -> bool:
    return _RE_INSIGHT.search(answer_markdown) is not None


def nudge_is_due(state: FeatureTipsState, *, session_id: str, thread_count: int, now: datetime) -> bool:
    nudge = state.recurring_nudge
    return (
        state.opted_out_at is None
        and nudge.clicked_at is None
        and nudge.shown_count < MAX_SHOWS
        and session_id not in nudge.shown_in
        and thread_count <= MAX_THREADS
        and (nudge.last_shown_at is None or now - nudge.last_shown_at >= SHOW_INTERVAL)
    )


def _thread_count(workspace_id: str, slack_user_id: str) -> int:
    # Only whether the count passes MAX_THREADS matters, so the count stops one row past it.
    return (
        SlackThreadTaskMapping.objects.filter(slack_workspace_id=workspace_id, mentioning_slack_user_id=slack_user_id)
        .values("id")[: MAX_THREADS + 1]
        .count()
    )


def recurring_nudges_for_answer(request: RecurringNudgeRequest) -> list[NudgeReply]:
    """The nudge buttons to add under a delivered answer, with the show already counted.

    The answer can also be the reply to an earlier click, so the conversion check runs here too.
    The gates run from the cheapest to the most expensive. The flag check is a network call, so it
    runs last and only for a person the nudge is due for.
    """
    if request.posthog_user is None:
        return []
    workspace_id = request.integration.integration_id
    state = get_state(workspace_id, request.slack_user_id)
    _track_conversion(request, state.recurring_nudge)
    if not cites_insight(request.answer_markdown):
        return []
    now = timezone.now()
    thread_count = _thread_count(workspace_id, request.slack_user_id)
    if not nudge_is_due(state, session_id=request.session_id, thread_count=thread_count, now=now):
        return []
    if not is_slack_app_recurring_nudge_enabled(request.integration, request.posthog_user.distinct_id):
        return []

    reserved = False

    def reserve(locked: FeatureTipsState) -> None:
        nonlocal reserved
        # Another answer for this person can count a show while the flag check runs.
        if not nudge_is_due(locked, session_id=request.session_id, thread_count=thread_count, now=now):
            return
        nudge = locked.recurring_nudge
        nudge.shown_count += 1
        nudge.shown_in.append(request.session_id)
        nudge.last_shown_at = now
        reserved = True

    # The show counts before the buttons post, so two answers that finish together cannot both
    # show the nudge. A post that then fails costs one show, which is the cheaper mistake.
    update_state(workspace_id, request.slack_user_id, reserve)
    return list(NUDGE_REPLIES.values()) if reserved else []


def record_recurring_nudge_click(
    integration: WorkspaceIntegration,
    *,
    slack_user_id: str,
    posthog_user: User | None,
    kind: RecurringNudgeKind,
    session_id: str,
    trace_id: str | None,
) -> None:
    now = timezone.now()

    def change(state: FeatureTipsState) -> None:
        state.recurring_nudge.clicked_at = now
        state.recurring_nudge.clicked_kind = kind.value

    update_state(integration.integration_id, slack_user_id, change)
    capture_slack_event(
        integration,
        "slack app recurring nudge clicked",
        slack_user_id=slack_user_id,
        posthog_user=posthog_user,
        nudge_kind=kind.value,
        slack_session_id=session_id,
        ai_trace_id=trace_id,
    )


def _created_since(team_id: int, user_id: int, since: datetime) -> str | None:
    # Deferred, because the subscriptions facade imports the slack_app facade, which imports this module,
    # and the alerts models stay off the slack import path.
    from products.alerts.backend.facade.api import enabled_alerts_created_by  # noqa: PLC0415
    from products.subscriptions.backend.facade.api import user_created_subscription_since  # noqa: PLC0415

    if user_created_subscription_since(team_id=team_id, user_id=user_id, since=since):
        return "subscription"

    if any(alert.created_at >= since for alert in enabled_alerts_created_by(team_ids=[team_id], user_id=user_id)):
        return "alert"
    return None


def _track_conversion(request: RecurringNudgeRequest, nudge: RecurringNudgeRecord) -> None:
    clicked_at = nudge.clicked_at
    if clicked_at is None or nudge.converted_at is not None or request.posthog_user is None:
        return
    now = timezone.now()
    if now - clicked_at > CONVERSION_WINDOW:
        return
    created = _created_since(request.integration.team_id, request.posthog_user.id, clicked_at)
    if created is None:
        return
    converted = False

    def change(state: FeatureTipsState) -> None:
        nonlocal converted
        # Two answers can finish together, and only one of them may count the conversion.
        if state.recurring_nudge.converted_at is None:
            state.recurring_nudge.converted_at = now
            converted = True

    update_state(request.integration.integration_id, request.slack_user_id, change)
    if converted:
        capture_slack_event(
            request.integration,
            "slack app recurring nudge converted",
            slack_user_id=request.slack_user_id,
            posthog_user=request.posthog_user,
            nudge_kind=nudge.clicked_kind,
            created=created,
            slack_session_id=request.session_id,
        )
