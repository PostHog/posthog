"""Daily pacing of self-driving spend.

Opt-in per project with `SignalTeamConfig.pace_daily_spend`. Each UTC day of the billing period gets an
equal share of what is left of the org's monthly self-driving spending limit. Once the org's spend today
reaches that share, new report research waits for the next day and scout runs skip. Signals are still
admitted and grouped, and work already underway finishes. `research_recovery.start_deferred_research_reports`
starts the deferred research again when the allowance has room.

The allowance is org-wide, because the limit is. Only orgs on spend billing with a limit are paced: the
legacy per-pull-request credits do not measure spend.
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from django.db.models import F
from django.db.models.functions import Coalesce, Now
from django.utils import timezone

import structlog
import dateutil.parser
import posthoganalytics
from temporalio import activity

from posthog.event_usage import groups
from posthog.models import Team
from posthog.temporal.common.metrics import get_metric_meter

from products.signals.backend.models import SignalReport, SignalTeamConfig
from products.signals.backend.usage import daily_spend

from ee.billing.quota_limiting import QuotaResource, self_driving_quota_resource

if TYPE_CHECKING:
    from posthog.models import Organization

logger = structlog.get_logger(__name__)

SELF_DRIVING_DAILY_PACING_FLAG = "self-driving-daily-pacing"


@dataclass(frozen=True, kw_only=True)
class DailyPacingGate:
    limited: bool
    allowance_credits: int | None
    spent_today_credits: int


UNPACED = DailyPacingGate(limited=False, allowance_credits=None, spent_today_credits=0)


def record_daily_pacing_check_failed_open() -> None:
    # Emit the meter directly rather than via products.signals.backend.temporal.metrics, whose package
    # __init__ imports modules that import this one.
    if not activity.in_activity():
        return
    get_metric_meter().create_counter(
        "signals_daily_pacing_check_failed_open_total",
        "Signals daily spend pacing checks that errored and failed open, bypassing pacing",
    ).add(1)


def daily_pacing_enabled(team: Team) -> bool:
    try:
        org_id = str(team.organization_id)
        return (
            posthoganalytics.feature_enabled(
                SELF_DRIVING_DAILY_PACING_FLAG,
                org_id,
                groups={"organization": org_id},
                group_properties={"organization": {"id": org_id}},
            )
            is True
        )
    except Exception:
        logger.warning("self_driving_daily_pacing_flag_check_failed", exc_info=True)
        return False


def daily_allowance_credits(*, limit: int, spent_before_today: int, day_start: datetime, period_end: datetime) -> int:
    """Today's equal share of the limit that is left, with today counted as one of the days left."""
    days_left = max(1, math.ceil((period_end - day_start).total_seconds() / 86400))
    return max(0, limit - spent_before_today) // days_left


@dataclass(frozen=True, kw_only=True)
class _PeriodSpend:
    before_today: int
    today: int


def _period_spend_credits(
    organization: "Organization", period_start: datetime, period_end: datetime, day_start: datetime
) -> _PeriodSpend:
    """Spend credits in the period before today and today, rounded per team and day as billing rounds them.

    Running spend counts against today, so research already underway uses up today's allowance.
    """
    before_today = 0
    today = 0
    for total in daily_spend(period_start, period_end, organization_id=organization.id, include_running=True):
        if total.trial_grant_id is not None:
            continue
        if total.day < day_start.date():
            before_today += round(total.spend)
        else:
            today += round(total.spend)
    return _PeriodSpend(before_today=before_today, today=today)


def daily_pacing_gate(team: Team) -> DailyPacingGate:
    """Fails open on any error. Blocking database I/O; wrap in `database_sync_to_async` from async code.

    Projects without pacing return after one indexed read. `team.organization` should be loaded.
    """
    try:
        if not SignalTeamConfig.objects.filter(team_id=team.id).values_list("pace_daily_spend", flat=True).first():
            return UNPACED
        organization = team.organization
        if self_driving_quota_resource(organization) != QuotaResource.SIGNALS_SPEND_CREDITS:
            return UNPACED
        usage = organization.usage or {}
        limit = (usage.get(QuotaResource.SIGNALS_SPEND_CREDITS.value) or {}).get("limit")
        period = usage.get("period")
        if limit is None or not period or not daily_pacing_enabled(team):
            return UNPACED
        period_start, period_end = dateutil.parser.isoparse(period[0]), dateutil.parser.isoparse(period[1])
        now = timezone.now()
        if not period_start <= now < period_end:
            return UNPACED
        day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        spend = _period_spend_credits(organization, period_start, period_end, day_start)
        allowance = daily_allowance_credits(
            limit=int(limit), spent_before_today=spend.before_today, day_start=day_start, period_end=period_end
        )
        return DailyPacingGate(
            limited=spend.today >= allowance, allowance_credits=allowance, spent_today_credits=spend.today
        )
    except Exception:
        logger.warning("signals_daily_pacing_check_failed_open", team_id=team.id, exc_info=True)
        record_daily_pacing_check_failed_open()
        return UNPACED


def capture_signal_report_daily_pacing_paused(
    team: Team, *, report_id: str | None, stage: str, gate: DailyPacingGate
) -> None:
    """Best-effort: telemetry must never fail the pipeline step that emitted it."""
    try:
        posthoganalytics.capture(
            event="signal_report_daily_pacing_paused",
            distinct_id=str(team.uuid),
            properties={
                "team_id": team.id,
                "organization_id": str(team.organization_id),
                "report_id": report_id,
                "stage": stage,
                "allowance_credits": gate.allowance_credits,
                "spent_today_credits": gate.spent_today_credits,
            },
            groups=groups(team.organization, team),
        )
    except Exception:
        logger.exception(
            "Failed to capture signal_report_daily_pacing_paused", report_id=report_id, team_id=team.id, stage=stage
        )


def defer_report_research(team_id: int, report_id: str) -> bool:
    """Hold a CANDIDATE report's research for the next day when today's allowance is used.

    Returns whether the report was deferred. A report in any other status is left alone, so a run
    that already claimed it finishes. The first deferral time is kept, so the sweep starts the
    oldest deferred research first.
    """
    team = Team.objects.select_related("organization").get(id=team_id)
    gate = daily_pacing_gate(team)
    if not gate.limited:
        return False
    deferred = SignalReport.objects.filter(id=report_id, team_id=team_id, status=SignalReport.Status.CANDIDATE).update(
        research_deferred_at=Coalesce(F("research_deferred_at"), Now())
    )
    if not deferred:
        return False
    capture_signal_report_daily_pacing_paused(team, report_id=report_id, stage="summary_entry", gate=gate)
    return True
