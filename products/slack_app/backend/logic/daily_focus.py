"""The daily work focus: the onboarding work focus again, every workday at a time the person picks, in their Slack
timezone. A sweep every 15 minutes starts a run for each person whose time has come, so a picked time off the
quarter hour runs up to 14 minutes late."""

import json
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.models.integration import SlackIntegration

from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.models import SlackDailyFocus, SlackUserProfileCache
from products.slack_app.backend.services.slack_messages import context_block
from products.slack_app.backend.services.slack_user_info import (
    get_slack_user_info,
    normalize_slack_response,
    persist_slack_user_info,
)
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration

logger = structlog.get_logger(__name__)

DEFAULT_DAILY_FOCUS_TIME = time(9, 0)
# pinned: Slack action id on DMs that people already have
DAILY_FOCUS_OFF_ACTION_ID = "slack_daily_focus:off"
DAILY_FOCUS_FOOTER_BLOCK_ID = "daily_focus_footer"
SWEEP_BATCH_SIZE = 1000
# A run this late, such as Friday's after a sweep outage that lasted into the weekend, is skipped.
STALE_AFTER = timedelta(hours=3)
# A run after days off reads back at most this far, which covers a weekend.
MAX_LOOKBACK = timedelta(days=4)
# pinned: analytics event names, renaming breaks dashboards
TURNED_ON_EVENT = "slack app daily work focus turned on"
TURNED_OFF_EVENT = "slack app daily work focus turned off"
TIME_CHANGED_EVENT = "slack app daily work focus time changed"
RUN_FINISHED_EVENT = "slack app daily work focus run finished"
# A mention checks the default once a day per person, so a busy thread costs a cache read, and a flag that turns on
# or a Slack MCP that connects is picked up by the next day.
DEFAULT_ON_CHECK_SECONDS = 24 * 3600


@frozen
class DailyFocusSettings:
    # None means the person never chose.
    enabled: bool | None
    at: time
    # The run the sweep claimed last, and whether its DM went out or started to.
    last_run_at: datetime | None = None
    already_sent: bool = False


@frozen
class DueDailyFocus:
    integration_id: int
    slack_team_id: str
    slack_user_id: str
    # The previous run time, as epoch seconds. The run reads the messages sent after it.
    since: int
    # The claimed run time, as epoch seconds. The row's last_run_at names it until the next sweep claims a newer run.
    run_at: int


def zone_named(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name) if name else ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def next_run_after(moment: datetime, zone: ZoneInfo, at: time) -> datetime:
    """The first workday (Monday to Friday) at ``at`` in ``zone`` that comes after ``moment``."""
    day = moment.astimezone(zone).date()
    while True:
        candidate = datetime.combine(day, at, tzinfo=zone)
        if day.weekday() < 5 and candidate > moment:
            return candidate.astimezone(UTC)
        day += timedelta(days=1)


def previous_run_before(scheduled: datetime, zone: ZoneInfo, at: time) -> datetime:
    """The workday run before ``scheduled``. A Monday run reads back to Friday's."""
    day = scheduled.astimezone(zone).date() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return datetime.combine(day, at, tzinfo=zone).astimezone(UTC)


def _next_run(now: datetime, zone: ZoneInfo, at: time, *, last_run_at: datetime | None) -> datetime:
    """The next workday run. A day that already had its run gets no second one, also after the time changes."""
    if last_run_at is not None:
        now = max(now, datetime.combine(last_run_at.astimezone(zone).date(), time.max, tzinfo=zone))
    return next_run_after(now, zone, at)


def person_zone(integration: WorkspaceIntegration, slack_user_id: str) -> ZoneInfo:
    """Refreshes the cached Slack profile when it is old, so a person who travels gets their new timezone. A profile
    cached before the timezone was stored has none, so it is fetched again instead of falling back to UTC."""
    slack = SlackIntegration(integration)
    try:
        user = get_slack_user_info(slack, integration, slack_user_id).get("user") or {}
        if isinstance(user, dict) and not user.get("tz"):
            fresh = normalize_slack_response(slack.client.users_info(user=slack_user_id))
            if fresh:
                persist_slack_user_info(integration, slack_user_id, fresh)
            user = fresh.get("user") or {}
    except Exception:
        logger.warning("slack_app_daily_focus_timezone_failed", integration_id=integration.id, exc_info=True)
        user = {}
    return zone_named(user.get("tz") if isinstance(user, dict) else None)


def cached_zone(integration_id: int, slack_user_id: str) -> ZoneInfo | None:
    """The timezone from the cached Slack profile, without a Slack call. None when the cache has none."""
    name = (
        SlackUserProfileCache.objects.filter(integration_id=integration_id, slack_user_id=slack_user_id)
        .values_list("tz", flat=True)
        .first()
    )
    return zone_named(name) if name else None


def parse_clock(value: object) -> time | None:
    """A time from Slack's timepicker, which sends "HH:mm"."""
    try:
        return time.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _person_rows(slack_workspace_id: str, slack_user_id: str) -> QuerySet[SlackDailyFocus]:
    # Keyed by the Slack user across the teams their workspace connects, so a person has one daily work focus.
    return SlackDailyFocus.objects.unscoped().filter(slack_workspace_id=slack_workspace_id, slack_user_id=slack_user_id)


class DailyFocusAccess(StrEnum):
    READY = "ready"
    # The run cannot read the person's Slack, and linking again would let it.
    RELINK = "relink"
    NONE = "none"


def daily_focus_access(integration: WorkspaceIntegration, slack_user_id: str) -> DailyFocusAccess:
    """Ready when the flag is on for the person and the run can read their Slack: through their Slack MCP, or with
    the token of their account link behind `slack-daily-focus-agent-light`. The Home tab controls and the runs need
    both."""
    # Deferred, because the agent module builds on this one.
    from products.slack_app.backend.logic.onboarding.daily_focus_agent import agent_access  # noqa: PLC0415

    return agent_access(integration, slack_user_id)


def can_run_daily_focus(integration: WorkspaceIntegration, slack_user_id: str) -> bool:
    return daily_focus_access(integration, slack_user_id) is DailyFocusAccess.READY


def resolve_daily_focus(slack_workspace_id: str, slack_user_id: str) -> DailyFocusSettings:
    row = _person_rows(slack_workspace_id, slack_user_id).first()
    if row is None:
        return DailyFocusSettings(enabled=None, at=DEFAULT_DAILY_FOCUS_TIME)
    already_sent = row.sent_at is not None and (row.last_run_at is None or row.sent_at >= row.last_run_at)
    return DailyFocusSettings(
        enabled=row.next_run_at is not None, at=row.at, last_run_at=row.last_run_at, already_sent=already_sent
    )


def _locked_row(integration: WorkspaceIntegration, slack_user_id: str) -> SlackDailyFocus:
    row, _ = (
        SlackDailyFocus.objects.unscoped()
        .select_for_update()
        .get_or_create(
            slack_workspace_id=integration.integration_id,
            slack_user_id=slack_user_id,
            defaults={"team_id": integration.team_id, "integration_id": integration.id, "at": DEFAULT_DAILY_FOCUS_TIME},
        )
    )
    return row


def turn_on_daily_focus(integration: WorkspaceIntegration, slack_user_id: str, *, source: str) -> ZoneInfo:
    """Returns the person's timezone, which the next run was scheduled in."""
    zone = person_zone(integration, slack_user_id)
    with transaction.atomic():
        row = _locked_row(integration, slack_user_id)
        row.team_id = integration.team_id
        row.integration_id = integration.id
        row.next_run_at = _next_run(timezone.now(), zone, row.at, last_run_at=row.last_run_at)
        row.save(update_fields=["team_id", "integration_id", "next_run_at", "updated_at"])
    capture_slack_event(integration, TURNED_ON_EVENT, slack_user_id=slack_user_id, source=source)
    return zone


def turn_off_daily_focus(integration: WorkspaceIntegration, slack_user_id: str, *, source: str) -> None:
    with transaction.atomic():
        row = _locked_row(integration, slack_user_id)
        row.next_run_at = None
        row.save(update_fields=["next_run_at", "updated_at"])
    capture_slack_event(integration, TURNED_OFF_EVENT, slack_user_id=slack_user_id, source=source)


def set_daily_focus_time(integration: WorkspaceIntegration, slack_user_id: str, at: time) -> None:
    """Keeps the daily work focus on or off. When it is on, the next run moves to the new time, from the next day
    when today's run already went out."""
    zone = person_zone(integration, slack_user_id)
    with transaction.atomic():
        row = _locked_row(integration, slack_user_id)
        row.at = at
        if row.next_run_at is not None:
            row.next_run_at = _next_run(timezone.now(), zone, at, last_run_at=row.last_run_at)
        row.save(update_fields=["at", "next_run_at", "updated_at"])
    capture_slack_event(integration, TIME_CHANGED_EVENT, slack_user_id=slack_user_id, at=at.strftime("%H:%M"))


def reschedule_daily_focus(integration: WorkspaceIntegration, slack_user_id: str, zone: ZoneInfo) -> None:
    """The sweep schedules the next run with the cached timezone, and a run refreshes it. A person who moved gets
    their next run at the right local time."""
    with transaction.atomic():
        row = _person_rows(integration.integration_id, slack_user_id).select_for_update().first()
        if row is None or row.next_run_at is None:
            return
        next_run_at = _next_run(timezone.now(), zone, row.at, last_run_at=row.last_run_at)
        if next_run_at != row.next_run_at:
            row.next_run_at = next_run_at
            row.save(update_fields=["next_run_at", "updated_at"])


def mark_daily_focus_sending(integration: WorkspaceIntegration, slack_user_id: str, run_at: datetime) -> bool:
    """Claims the DM of the run that the sweep claimed at ``run_at``, before it goes out. False when a retry already
    did, or when a later sweep claimed a newer run, so the person never gets a day twice or a stale day."""
    not_sent_this_run = Q(sent_at__isnull=True) | Q(sent_at__lt=F("last_run_at"))
    return bool(
        _person_rows(integration.integration_id, slack_user_id)
        .filter(not_sent_this_run, last_run_at=run_at)
        .update(sent_at=timezone.now())
    )


@frozen
class RerunDailyFocus:
    # The run reads the messages sent after this.
    since: datetime
    # The claimed run time, which the row's last_run_at names until another run claims a newer one.
    run_at: datetime


def claim_daily_focus_rerun(
    integration: WorkspaceIntegration, slack_user_id: str, zone: ZoneInfo
) -> RerunDailyFocus | None:
    """Claims a run now for a person whose daily work focus is on. The run reads the same window as a scheduled run
    today. A future scheduled run stays where it is, and reads back only to this run. None when the daily work focus
    is off."""
    # Whole seconds, because the run carries run_at as epoch seconds and the send claim compares it with last_run_at.
    run_at = timezone.now().replace(microsecond=0)
    with transaction.atomic():
        row = _person_rows(integration.integration_id, slack_user_id).select_for_update().first()
        if row is None or row.next_run_at is None:
            return None
        row.last_run_at = run_at
        # A due run that the sweep did not claim yet would claim last_run_at back from this run, so its send guard
        # would drop this run's DM. This run takes its place.
        if row.next_run_at <= run_at:
            row.next_run_at = next_run_after(run_at, zone, row.at)
        row.save(update_fields=["last_run_at", "next_run_at", "updated_at"])
    return RerunDailyFocus(since=max(previous_run_before(run_at, zone, row.at), run_at - MAX_LOOKBACK), run_at=run_at)


def stop_daily_focus_without_installation(slack_workspace_id: str, slack_user_id: str, integration_id: int) -> None:
    """Turns the daily work focus off when its installation is gone, and keeps the picked time. The person turns it
    on again from the Home tab of an installation that remains."""
    _person_rows(slack_workspace_id, slack_user_id).filter(integration_id=integration_id).update(next_run_at=None)


def claim_due_daily_focus(now: datetime, *, limit: int = SWEEP_BATCH_SIZE) -> list[DueDailyFocus]:
    """Moves each due person to their next workday before their run starts, so a sweep that runs twice never sends
    a day twice. A run that then fails to start is skipped for that day, not sent twice."""
    with transaction.atomic():
        # The sweep runs for every team at once.
        rows = list(
            SlackDailyFocus.objects.unscoped()
            .select_for_update(skip_locked=True)
            .filter(next_run_at__lte=now)
            .order_by("next_run_at")[:limit]
        )
        zones = {
            (profile["integration_id"], profile["slack_user_id"]): profile["tz"]
            for profile in SlackUserProfileCache.objects.filter(
                integration_id__in={row.integration_id for row in rows},
                slack_user_id__in={row.slack_user_id for row in rows},
            ).values("integration_id", "slack_user_id", "tz")
        }
        due = []
        for row in rows:
            scheduled = row.next_run_at
            if scheduled is None:
                continue
            zone = zone_named(zones.get((row.integration_id, row.slack_user_id)))
            if now - scheduled > STALE_AFTER:
                # Today's run still goes out when its time is recent, through the next sweep.
                row.next_run_at = next_run_after(now - STALE_AFTER, zone, row.at)
                continue
            row.next_run_at = _next_run(now, zone, row.at, last_run_at=scheduled)
            since = max(row.last_run_at or previous_run_before(scheduled, zone, row.at), scheduled - MAX_LOOKBACK)
            row.last_run_at = scheduled
            due.append(
                DueDailyFocus(
                    integration_id=row.integration_id,
                    slack_team_id=row.slack_workspace_id,
                    slack_user_id=row.slack_user_id,
                    since=int(since.timestamp()),
                    run_at=int(scheduled.timestamp()),
                )
            )
        SlackDailyFocus.objects.unscoped().bulk_update(rows, ["next_run_at", "last_run_at"])
    return due


def daily_focus_footer_block(integration: WorkspaceIntegration, at: time, zone: ZoneInfo, *, first: bool) -> dict:
    clock = at.strftime("%H:%M")
    text = (
        f"📅 I'll send you this every workday at {clock} ({zone.key})."
        if first
        else f"📅 Every workday at {clock} ({zone.key})"
    )
    return {
        "type": "section",
        "block_id": DAILY_FOCUS_FOOTER_BLOCK_ID,
        "text": {"type": "mrkdwn", "text": text},
        "accessory": {
            "type": "button",
            "text": {"type": "plain_text", "text": "Turn off"},
            "action_id": DAILY_FOCUS_OFF_ACTION_ID,
            "value": json.dumps({"integration_id": integration.id}, separators=(",", ":")),
        },
    }


def daily_focus_off_blocks(blocks: list[dict]) -> list[dict]:
    """The DM's blocks with the footer saying the daily work focus is off, and no button to turn it off again."""
    off = {
        **context_block("📅 Your daily work focus is off. You can turn it back on in the Home tab."),
        "block_id": DAILY_FOCUS_FOOTER_BLOCK_ID,
    }
    return [off if block.get("block_id") == DAILY_FOCUS_FOOTER_BLOCK_ID else block for block in blocks]


def turn_on_daily_focus_by_default(integration: WorkspaceIntegration, slack_user_id: str, *, source: str) -> None:
    """Turns the daily work focus on for a person who can run it and never chose. A person who turned it off has a
    row and stays off. The row is read first, because it is the cheapest check and settles most people. Never
    raises, so the caller's Slack response still goes out."""
    try:
        if resolve_daily_focus(integration.integration_id, slack_user_id).enabled is None and can_run_daily_focus(
            integration, slack_user_id
        ):
            turn_on_daily_focus(integration, slack_user_id, source=source)
    except Exception:
        logger.warning("slack_app_daily_focus_default_failed", slack_user_id=slack_user_id, exc_info=True)


def turn_on_daily_focus_on_mention(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    """The default for a person who only tags PostHog and never opens the Home tab, at most once a day."""
    if cache.add(
        f"slack_app:daily_focus_default:{integration.integration_id}:{slack_user_id}", 1, DEFAULT_ON_CHECK_SECONDS
    ):
        turn_on_daily_focus_by_default(integration, slack_user_id, source="mention_default")


def report_daily_focus_run(integration: WorkspaceIntegration, slack_user_id: str, outcome: str) -> None:
    """Every daily run ends here, also a quiet day or a run that cannot send, so adoption counts runs and not only
    DMs."""
    capture_slack_event(integration, RUN_FINISHED_EVENT, slack_user_id=slack_user_id, outcome=outcome)
