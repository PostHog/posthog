"""What a Slack workspace saw and did with the app by the time it uninstalled.

``slack app uninstalled`` carries these as properties, so churn analysis can read them from one event instead
of joining the install, mention, onboarding and settings events. Each region captures its own uninstall event,
so the context reads only this region's rows.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime

from django.db.models import Count, Max, Q
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen

from products.slack_app.backend.logic.feature_tips.state import parse_state
from products.slack_app.backend.models import (
    ChannelWelcomeMode,
    SlackDailyFocus,
    SlackSettings,
    SlackThreadTaskMapping,
    ThreadJoinMode,
    UntaggedFollowupMode,
)
from products.slack_app.backend.services.slack_settings import mode_from_stored, parse_onboarding
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration

logger = structlog.get_logger(__name__)


@frozen
class UninstallContext:
    days_since_install: int
    # A thread opens with the mention that starts its task, so follow-up mentions in that thread do not count.
    mention_thread_count: int
    mentioning_user_count: int
    days_since_last_mention_thread: int | None
    unprompted_answers_auto_user_count: int
    unprompted_answers_off_user_count: int
    untagged_followup_auto_user_count: int
    thread_join_restricted_user_count: int
    channel_welcome_mode: str
    onboarding_dm_user_count: int
    onboarding_completed_user_count: int
    onboarding_reminder_user_count: int
    work_focus_dm_user_count: int
    daily_focus_on_user_count: int
    daily_focus_sent_user_count: int
    feature_tips_shown_count: int
    interview_invited_user_count: int
    plan_tier: str


def uninstall_properties(slack_team_id: str, integrations: Sequence[WorkspaceIntegration]) -> dict[str, object]:
    """The uninstall context as event properties, or none when it cannot be read, so the event still goes out."""
    try:
        return asdict(uninstall_context(slack_team_id, integrations))
    except Exception:
        logger.exception("slack_app_uninstall_context_failed", slack_team_id=slack_team_id)
        return {}


def uninstall_context(slack_team_id: str, integrations: Sequence[WorkspaceIntegration]) -> UninstallContext:
    now = timezone.now()
    threads = SlackThreadTaskMapping.objects.filter(slack_workspace_id=slack_team_id).aggregate(
        count=Count("id"),
        users=Count("mentioning_slack_user_id", distinct=True),
        latest=Max("created_at"),
    )
    daily_focus = (
        SlackDailyFocus.objects.unscoped()
        .filter(slack_workspace_id=slack_team_id)
        .aggregate(
            on=Count("id", filter=Q(next_run_at__isnull=False)),
            sent=Count("id", filter=Q(sent_at__isnull=False)),
        )
    )

    # Unset and unknown values resolve the way the code that acts on them resolves them.
    welcome_mode = ChannelWelcomeMode.CHANNEL
    question_auto = question_off = followup_auto = join_restricted = 0
    onboarding_dm = onboarding_completed = onboarding_reminded = work_focus_dm = 0
    tips_shown = interview_invited = 0
    rows = SlackSettings.objects.filter(slack_workspace_id=slack_team_id).values_list(
        "slack_user_id",
        "untagged_question_mode",
        "untagged_followup_mode",
        "thread_join_mode",
        "channel_welcome_mode",
        "onboarding",
        "feature_tips",
    )
    for slack_user_id, question, followup, join, welcome, onboarding, feature_tips in rows:
        if slack_user_id is None:
            welcome_mode = mode_from_stored(
                welcome, ChannelWelcomeMode, unset=ChannelWelcomeMode.CHANNEL, unknown=ChannelWelcomeMode.OFF
            )
            continue
        question_mode = _untagged_mode(question)
        question_auto += question_mode == UntaggedFollowupMode.AUTO
        question_off += question_mode == UntaggedFollowupMode.NEVER
        followup_auto += _untagged_mode(followup) == UntaggedFollowupMode.AUTO
        join_restricted += (
            mode_from_stored(join, ThreadJoinMode, unset=ThreadJoinMode.ALLOW, unknown=ThreadJoinMode.NEVER)
            != ThreadJoinMode.ALLOW
        )
        state = parse_onboarding(onboarding)
        if state is not None:
            onboarding_dm += state.root_ts is not None
            onboarding_completed += state.completed
            onboarding_reminded += state.reminded_at is not None
            work_focus_dm += state.work_focus_at is not None
        if feature_tips:
            tips = parse_state(feature_tips)
            tips_shown += sum(record.times_shown for record in tips.shown.values())
            interview_invited += tips.interview_invited_at is not None

    return UninstallContext(
        days_since_install=_days_since(min(row.created_at for row in integrations), now),
        mention_thread_count=threads["count"],
        mentioning_user_count=threads["users"],
        days_since_last_mention_thread=None if threads["latest"] is None else _days_since(threads["latest"], now),
        unprompted_answers_auto_user_count=question_auto,
        unprompted_answers_off_user_count=question_off,
        untagged_followup_auto_user_count=followup_auto,
        thread_join_restricted_user_count=join_restricted,
        channel_welcome_mode=welcome_mode.value,
        onboarding_dm_user_count=onboarding_dm,
        onboarding_completed_user_count=onboarding_completed,
        onboarding_reminder_user_count=onboarding_reminded,
        work_focus_dm_user_count=work_focus_dm,
        daily_focus_on_user_count=daily_focus["on"],
        daily_focus_sent_user_count=daily_focus["sent"],
        feature_tips_shown_count=tips_shown,
        interview_invited_user_count=interview_invited,
        # The event is captured against the first integration, so its organization is the one the event names.
        plan_tier=integrations[0].team.organization.get_plan_tier(),
    )


def _untagged_mode(stored: str | None) -> UntaggedFollowupMode:
    return mode_from_stored(
        stored, UntaggedFollowupMode, unset=UntaggedFollowupMode.ASK, unknown=UntaggedFollowupMode.NEVER
    )


def _days_since(moment: datetime, now: datetime) -> int:
    return (now - moment).days
