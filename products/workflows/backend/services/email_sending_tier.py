from datetime import datetime, timedelta
from typing import Any, Optional

from django.conf import settings
from django.utils import timezone

import structlog

from posthog.api.app_metrics2 import fetch_app_metric_daily_totals_by_team
from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.dataclasses import frozen
from posthog.models.activity_logging.activity_log import Trigger
from posthog.models.organization import Organization
from posthog.plugins.plugin_server_api import reload_team_workflows_config_on_workers

from products.workflows.backend.facade.contracts import TierDecision
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig
from products.workflows.backend.services.email_sending_tier_audit import log_email_sending_tier_change
from products.workflows.backend.utils.email_sending_tiers import (
    MIN_EMAIL_SENDING_TIER,
    get_email_sending_tier_limits,
    max_email_sending_tier,
    min_days_at_tier,
)

logger = structlog.get_logger(__name__)

APP_SOURCE = "hog_flow"

SENT_METRIC = "email_sent"
HARD_BOUNCE_METRIC = "email_bounced_hard"
COMPLAINT_METRIC = "email_blocked"


RATE_DEMOTION_REASONS = frozenset({"rates_above_threshold", "workflow_auto_paused", "ses_reputation_high"})


@frozen
class TeamSendingHistory:
    """What a team's workflow email metrics say over the trailing rate window."""

    team_id: int
    sent: int
    hard_bounced: int
    complained: int
    auto_paused: bool
    daily_sends: dict[str, int]

    @property
    def complaint_rate(self) -> float:
        return min(1.0, self.complained / self.sent) if self.sent else 0.0

    @property
    def hard_bounce_rate(self) -> float:
        return min(1.0, self.hard_bounced / self.sent) if self.sent else 0.0

    @property
    def complaints_are_clean(self) -> bool:
        if self.sent == 0:
            return self.complained < settings.WORKFLOWS_EMAIL_TIER_COMPLAINT_COUNT_BACKSTOP
        return not (
            self.complaint_rate > settings.WORKFLOWS_EMAIL_TIER_MAX_COMPLAINT_RATE
            and (
                self.sent >= settings.WORKFLOWS_EMAIL_TIER_COMPLAINT_RATE_MIN_SENDS
                or self.complained >= settings.WORKFLOWS_EMAIL_TIER_COMPLAINT_COUNT_BACKSTOP
            )
        )

    @property
    def bounces_are_clean(self) -> bool:
        return not (
            self.hard_bounce_rate > settings.WORKFLOWS_EMAIL_TIER_MAX_BOUNCE_RATE
            and self.sent >= settings.WORKFLOWS_EMAIL_TIER_BOUNCE_RATE_MIN_SENDS
        )

    @property
    def rates_are_clean(self) -> bool:
        return self.complaints_are_clean and self.bounces_are_clean

    @property
    def observed_rates_are_clean(self) -> bool:
        return (
            self.hard_bounce_rate <= settings.WORKFLOWS_EMAIL_TIER_MAX_BOUNCE_RATE
            and self.complaint_rate <= settings.WORKFLOWS_EMAIL_TIER_MAX_COMPLAINT_RATE
        )


@frozen
class SesTenantState:
    """AWS's own view of the team's SES tenant, synced by the tenant-state tasks.

    This complements our internal rates rather than duplicating them: AWS measures the complaint
    rate against mail sent to FBL-providing domains only, while our rate divides by all sends, so
    ours reads systematically lower for teams whose audience skews toward non-FBL domains. A team
    can look clean to us while AWS is about to pause its tenant.
    """

    sending_status: str = ""
    reputation_impact: str = ""

    @property
    def is_paused(self) -> bool:
        return self.sending_status.strip().upper() == "DISABLED"

    @property
    def impact(self) -> str:
        return self.reputation_impact.strip().upper()

    @property
    def is_verified_clean(self) -> bool:
        return self.sending_status.strip().upper() == "ENABLED" and self.impact in ("", "NONE")


@frozen
class AccountTrust:
    has_active_subscription: Optional[bool]
    highest_trust_score: Optional[int] = None

    @classmethod
    def from_organization(cls, organization: Organization) -> "AccountTrust":
        from ee.billing.quota_limiting import (  # noqa: PLC0415 — keeps the quota limiting stack off the import path
            GRACE_PERIOD_EXEMPT_RESOURCES,
        )

        credit_resources = {resource.value for resource in GRACE_PERIOD_EXEMPT_RESOURCES}
        scores = [
            score
            for product, score in (organization.customer_trust_scores or {}).items()
            if product not in credit_resources and isinstance(score, int)
        ]
        return cls(
            has_active_subscription=organization.has_active_subscription,
            highest_trust_score=max(scores, default=None),
        )


def trusted_floor_tier(trust: Optional[AccountTrust]) -> int:
    floor = settings.WORKFLOWS_EMAIL_TIER_TRUSTED_FLOOR_TIER
    if floor <= MIN_EMAIL_SENDING_TIER or trust is None or trust.has_active_subscription is not True:
        return MIN_EMAIL_SENDING_TIER
    score = trust.highest_trust_score
    if score is None or score < settings.WORKFLOWS_EMAIL_TIER_TRUSTED_MIN_SCORE:
        return MIN_EMAIL_SENDING_TIER
    return min(floor, max_email_sending_tier())


def highest_qualifying_tier(daily_sends: dict[str, int], *, since: Optional[datetime] = None) -> int:
    """
    Highest tier the team's send volume has earned.

    Clearing a tier's use bar earns the tier above it, so the walk stops at the first tier whose bar
    the team did not meet on enough separate days. It never returns more than the top tier.
    """
    min_days = settings.WORKFLOWS_EMAIL_TIER_MIN_ACTIVE_DAYS
    ratio = settings.WORKFLOWS_EMAIL_TIER_MIN_DAILY_USE_RATIO
    since_key = since.strftime("%Y-%m-%d") if since else None
    counted = {day: sent for day, sent in daily_sends.items() if since_key is None or day > since_key}

    tier = MIN_EMAIL_SENDING_TIER
    top = max_email_sending_tier()
    while tier < top:
        bar = get_email_sending_tier_limits(tier).per_day * ratio
        days_at_bar = sum(1 for sent in counted.values() if sent >= bar)
        if days_at_bar < min_days:
            break
        tier += 1
    return tier


def decide_tier(
    *,
    history: TeamSendingHistory,
    current_tier: int,
    tier_updated_at: Optional[datetime],
    suspended: bool,
    recent_history: Optional[TeamSendingHistory] = None,
    tenant_state: Optional[SesTenantState] = None,
    last_rate_demotion_at: Optional[datetime] = None,
    demotion_window_start: Optional[datetime] = None,
    account_trust: Optional[AccountTrust] = None,
    now: Optional[datetime] = None,
    require_time_at_tier: bool = True,
    single_step: bool = True,
) -> TierDecision:
    """
    The tier a team should hold, given its sending history.

    `history` covers the promotion window and `recent_history` the shorter demotion window, so an
    incident demotes while it is fresh but stops holding the team down once it ages out of the
    short window, while promotion still requires the full window to be clean. Callers with a
    single window (the backfill) omit `recent_history`.

    `tenant_state` carries AWS's per-tenant verdict, which sees the FBL-correct complaint rate
    our internal metrics dilute (see SesTenantState). A paused tenant drops to the bottom, a
    HIGH reputation impact demotes, and any non-clean impact blocks promotion.

    `demotion_window_start` is the first moment `recent_history` covers. The window is cut on whole
    days, so it can still hold the day of the last rate demotion after the cooldown ends. Until that
    day leaves it, its rates and auto-pause metrics may be the incident already demoted for, so they
    do not demote again. An SES HIGH impact is read live, so it still demotes.

    `account_trust` lifts an established paying account straight to its trusted floor (see
    trusted_floor_tier), skipping the dwell and the use bar. The backfill omits it.

    `require_time_at_tier` and `single_step` are both off for the backfill, which reads a long
    history at once and must land an established sender on its real tier immediately instead of
    walking it up one step per run.
    """
    now = now or timezone.now()
    top = max_email_sending_tier()
    recent = recent_history or history
    tenant = tenant_state or SesTenantState()

    if suspended:
        return TierDecision(
            team_id=history.team_id,
            previous_tier=current_tier,
            new_tier=MIN_EMAIL_SENDING_TIER,
            reason="staff_suspension",
        )

    if tenant.is_paused:
        return TierDecision(
            team_id=history.team_id,
            previous_tier=current_tier,
            new_tier=MIN_EMAIL_SENDING_TIER,
            reason="ses_tenant_paused",
        )

    if recent.auto_paused or not recent.rates_are_clean or tenant.impact == "HIGH":
        cooldown = timedelta(days=settings.WORKFLOWS_EMAIL_TIER_DEMOTION_COOLDOWN_DAYS)
        in_cooldown = last_rate_demotion_at is not None and now - last_rate_demotion_at < cooldown
        window_holds_last_demotion = (
            last_rate_demotion_at is not None
            and demotion_window_start is not None
            and demotion_window_start <= last_rate_demotion_at
        )
        if in_cooldown or (window_holds_last_demotion and tenant.impact != "HIGH"):
            return TierDecision(
                team_id=history.team_id,
                previous_tier=current_tier,
                new_tier=current_tier,
                reason="demotion_cooldown",
            )
        if window_holds_last_demotion:
            demotion_reason = "ses_reputation_high"
        elif recent.auto_paused:
            demotion_reason = "workflow_auto_paused"
        elif not recent.rates_are_clean:
            demotion_reason = "rates_above_threshold"
        else:
            demotion_reason = "ses_reputation_high"
        return TierDecision(
            team_id=history.team_id,
            previous_tier=current_tier,
            new_tier=max(MIN_EMAIL_SENDING_TIER, current_tier - 1),
            reason=demotion_reason,
        )

    trusted_floor = (
        trusted_floor_tier(account_trust)
        if last_rate_demotion_at is None
        and history.observed_rates_are_clean
        and recent.observed_rates_are_clean
        and tenant.is_verified_clean
        else MIN_EMAIL_SENDING_TIER
    )

    decay_days = settings.WORKFLOWS_EMAIL_TIER_INACTIVITY_DECAY_DAYS
    if (
        decay_days > 0
        and current_tier > trusted_floor
        and history.sent == 0
        and tier_updated_at is not None
        and now - tier_updated_at >= timedelta(days=decay_days)
    ):
        return TierDecision(
            team_id=history.team_id,
            previous_tier=current_tier,
            new_tier=current_tier - 1,
            reason="inactive",
        )

    if current_tier >= top:
        return TierDecision(
            team_id=history.team_id, previous_tier=current_tier, new_tier=current_tier, reason="already_top_tier"
        )

    if not history.rates_are_clean:
        return TierDecision(
            team_id=history.team_id, previous_tier=current_tier, new_tier=current_tier, reason="rates_recovering"
        )

    if tenant.impact not in ("", "NONE"):
        return TierDecision(
            team_id=history.team_id,
            previous_tier=current_tier,
            new_tier=current_tier,
            reason="ses_reputation_not_clean",
        )

    if trusted_floor > current_tier:
        return TierDecision(
            team_id=history.team_id, previous_tier=current_tier, new_tier=trusted_floor, reason="trusted_account"
        )

    if require_time_at_tier:
        anchor = tier_updated_at
        if anchor is not None and now - anchor < timedelta(days=min_days_at_tier(current_tier)):
            return TierDecision(
                team_id=history.team_id, previous_tier=current_tier, new_tier=current_tier, reason="too_soon"
            )

    if require_time_at_tier:
        since = tier_updated_at
    else:
        decay_days = settings.WORKFLOWS_EMAIL_TIER_INACTIVITY_DECAY_DAYS
        since = now - timedelta(days=decay_days) if decay_days > 0 else None
    earned = highest_qualifying_tier(history.daily_sends, since=since)
    if earned <= current_tier:
        return TierDecision(
            team_id=history.team_id, previous_tier=current_tier, new_tier=current_tier, reason="tier_not_used_enough"
        )

    new_tier = min(current_tier + 1, top) if single_step else min(earned, top)
    return TierDecision(team_id=history.team_id, previous_tier=current_tier, new_tier=new_tier, reason="clean_and_used")


def build_sending_histories(
    *,
    after: datetime,
    before: Optional[datetime] = None,
    team_ids: Optional[list[int]] = None,
    workload: Workload = Workload.DEFAULT,
) -> dict[int, TeamSendingHistory]:
    """Read every team's workflow email metrics for the window in one grouped query."""
    daily_by_team = _fetch_daily_metrics(after=after, before=before, team_ids=team_ids, workload=workload)
    return {team_id: _history_from_daily(team_id, days) for team_id, days in daily_by_team.items()}


@frozen
class SendingHistoryWindows:
    """Per-team sending histories over the promotion window and the shorter demotion window."""

    window: dict[int, TeamSendingHistory]
    recent: dict[int, TeamSendingHistory]


def build_sending_history_windows(
    *,
    after: datetime,
    recent_after: datetime,
    before: Optional[datetime] = None,
    team_ids: Optional[list[int]] = None,
    feature: Feature = Feature.ENRICHMENT,
    workload: Workload = Workload.DEFAULT,
) -> SendingHistoryWindows:
    """The full promotion window and the shorter demotion window, from one query.

    The recent window is cut on calendar days (UTC), matching the day granularity the metrics are
    fetched at, so its edge can be up to a day coarser than `recent_after`.
    """
    daily_by_team = _fetch_daily_metrics(
        after=after, before=before, team_ids=team_ids, workload=workload, feature=feature
    )
    recent_key = recent_after.strftime("%Y-%m-%d")
    return SendingHistoryWindows(
        window={team_id: _history_from_daily(team_id, days) for team_id, days in daily_by_team.items()},
        recent={
            team_id: _history_from_daily(team_id, {day: counts for day, counts in days.items() if day >= recent_key})
            for team_id, days in daily_by_team.items()
        },
    )


def _fetch_daily_metrics(
    *,
    after: datetime,
    before: Optional[datetime],
    team_ids: Optional[list[int]],
    workload: Workload = Workload.DEFAULT,
    feature: Feature = Feature.ENRICHMENT,
) -> dict[int, dict[str, dict[str, int]]]:
    auto_pause_metrics = [name for name in settings.WORKFLOWS_EMAIL_TIER_AUTO_PAUSE_METRIC_NAMES if name]
    metric_names = [SENT_METRIC, HARD_BOUNCE_METRIC, COMPLAINT_METRIC, *auto_pause_metrics]
    with tags_context(product=Product.WORKFLOWS, feature=feature):
        return fetch_app_metric_daily_totals_by_team(
            app_source=APP_SOURCE,
            name=metric_names,
            after=after,
            before=before,
            team_ids=team_ids,
            workload=workload,
        )


def _history_from_daily(team_id: int, days: dict[str, dict[str, int]]) -> TeamSendingHistory:
    auto_pause_metrics = [name for name in settings.WORKFLOWS_EMAIL_TIER_AUTO_PAUSE_METRIC_NAMES if name]
    return TeamSendingHistory(
        team_id=team_id,
        sent=sum(counts.get(SENT_METRIC, 0) for counts in days.values()),
        hard_bounced=sum(counts.get(HARD_BOUNCE_METRIC, 0) for counts in days.values()),
        complained=sum(counts.get(COMPLAINT_METRIC, 0) for counts in days.values()),
        auto_paused=any(counts.get(metric, 0) > 0 for counts in days.values() for metric in auto_pause_metrics),
        daily_sends={day: counts.get(SENT_METRIC, 0) for day, counts in days.items() if counts.get(SENT_METRIC, 0)},
    )


def _empty_history(team_id: int) -> TeamSendingHistory:
    return TeamSendingHistory(team_id=team_id, sent=0, hard_bounced=0, complained=0, auto_paused=False, daily_sends={})


def apply_tier_decision(
    config: TeamWorkflowsConfig,
    decision: TierDecision,
    *,
    trigger: Trigger | None = None,
    user_id: int | None = None,
    was_impersonated: bool = False,
) -> bool:
    """Persist a tier change. Returns whether anything was written."""
    if not decision.changed:
        return False

    fields: dict[str, Any] = {
        "email_sending_tier": decision.new_tier,
        "email_sending_tier_updated_at": timezone.now(),
    }
    if decision.reason in RATE_DEMOTION_REASONS:
        fields["email_sending_tier_demoted_at"] = timezone.now()

    updated = TeamWorkflowsConfig.objects.filter(
        team_id=decision.team_id,
        email_sending_tier=decision.previous_tier,
        email_sending_tier_pinned=False,
        email_sending_suspended_at__isnull=config.email_sending_suspended_at is None,
        email_sending_tier_demoted_at__isnull=config.email_sending_tier_demoted_at is None,
    ).update(**fields)
    if not updated:
        return False

    logger.info(
        "workflows_email_sending_tier_changed",
        team_id=decision.team_id,
        previous_tier=decision.previous_tier,
        new_tier=decision.new_tier,
        reason=decision.reason,
    )
    log_email_sending_tier_change(
        config.team,
        previous_tier=decision.previous_tier,
        new_tier=decision.new_tier,
        reason=decision.reason,
        pin_change=(False, False),
        trigger=trigger,
        user_id=user_id,
        was_impersonated=was_impersonated,
    )
    return True


def recompute_email_sending_tiers(
    team_ids: Optional[list[int]] = None,
    *,
    trigger: Trigger | None = None,
    user_id: int | None = None,
    was_impersonated: bool = False,
    only_reasons: frozenset[str] | None = None,
) -> list[TierDecision]:
    """
    Move every candidate team at most one tier, up or down.

    Candidates are teams that sent workflow email in the window plus teams whose stored state can
    only be corrected by a run: a suspended team owed a demotion, any team already above tier 0, and
    a team at tier 0 with a healthy tenant, which may qualify for the trusted floor before it sends.
    A pinned team is skipped in both directions. With `only_reasons`, a decision for any other
    reason is neither applied nor returned.

    Returns every decision, including holds (`changed` False, with the reason), so callers like the
    admin recompute action can say why a team did not move. A changed decision whose write lost to
    a concurrent staff change is dropped: the stored state moved underneath it, so neither the
    change nor its reason describes the row anymore.
    """
    now = timezone.now()
    after = now - timedelta(days=settings.WORKFLOWS_EMAIL_TIER_RATE_WINDOW_DAYS)
    recent_after = now - timedelta(days=settings.WORKFLOWS_EMAIL_TIER_DEMOTION_WINDOW_DAYS)
    windows = build_sending_history_windows(after=after, recent_after=recent_after, team_ids=team_ids)
    histories = windows.window
    demotion_window_start = recent_after.replace(hour=0, minute=0, second=0, microsecond=0)

    stateful_teams = TeamWorkflowsConfig.objects.filter(email_sending_tier_pinned=False).exclude(
        email_sending_tier=MIN_EMAIL_SENDING_TIER, email_sending_suspended_at__isnull=True
    )
    floor_candidates = TeamWorkflowsConfig.objects.filter(
        email_sending_tier_pinned=False,
        email_sending_tier=MIN_EMAIL_SENDING_TIER,
        email_sending_tier_demoted_at__isnull=True,
        email_sending_suspended_at__isnull=True,
        ses_tenant_sending_status="ENABLED",
        ses_tenant_reputation_impact__in=["", "NONE"],
    )
    if team_ids is not None:
        stateful_teams = stateful_teams.filter(team_id__in=team_ids)
        floor_candidates = floor_candidates.filter(team_id__in=team_ids)

    candidate_ids = (
        set(histories)
        | set(stateful_teams.values_list("team_id", flat=True))
        | set(floor_candidates.values_list("team_id", flat=True))
    )
    if not candidate_ids:
        return []

    configs = {
        config.team_id: config
        for config in TeamWorkflowsConfig.objects.filter(team_id__in=candidate_ids)
        .select_related("team__organization")
        .only(
            "email_sending_tier",
            "email_sending_tier_pinned",
            "email_sending_tier_updated_at",
            "email_sending_tier_demoted_at",
            "email_sending_suspended_at",
            "ses_tenant_sending_status",
            "ses_tenant_reputation_impact",
            "team__created_at",
            "team__name",
            "team__organization_id",
            "team__organization__has_active_subscription",
            "team__organization__customer_trust_scores",
        )
    }

    decisions: list[TierDecision] = []
    for team_id in sorted(candidate_ids):
        config = configs.get(team_id)
        if config is None:
            continue
        if config.email_sending_tier_pinned:
            continue

        decision = decide_tier(
            history=histories.get(team_id) or _empty_history(team_id),
            recent_history=windows.recent.get(team_id) or _empty_history(team_id),
            current_tier=config.email_sending_tier,
            tier_updated_at=config.email_sending_tier_updated_at or config.team.created_at,
            suspended=config.email_sending_suspended_at is not None,
            tenant_state=SesTenantState(
                sending_status=config.ses_tenant_sending_status,
                reputation_impact=config.ses_tenant_reputation_impact,
            ),
            last_rate_demotion_at=config.email_sending_tier_demoted_at,
            demotion_window_start=demotion_window_start,
            account_trust=AccountTrust.from_organization(config.team.organization),
        )
        if only_reasons is not None and decision.reason not in only_reasons:
            continue
        if not decision.changed or apply_tier_decision(
            config, decision, trigger=trigger, user_id=user_id, was_impersonated=was_impersonated
        ):
            decisions.append(decision)
    return decisions


def recompute_email_sending_tier_for_team(
    team_id: int, *, user_id: int | None = None, was_impersonated: bool = False
) -> Optional[TierDecision]:
    """
    Recompute one team now, so a staff suspension takes its tier down without waiting for the
    next periodic run. Returns the decision, held or applied, so the caller can say why a team
    did not move. None means the team was not evaluated at all: it is pinned, it has no config
    row, or its state changed while recomputing.
    """
    decisions = recompute_email_sending_tiers(team_ids=[team_id], user_id=user_id, was_impersonated=was_impersonated)
    return decisions[0] if decisions else None


def raise_trusted_floor_for_team(team_id: int) -> Optional[TierDecision]:
    """
    Give a qualifying team its trusted floor now, without waiting for the daily sweep. Applies only
    the floor raise: any other change waits for the sweep, which also sends its notifications.
    """
    config = (
        TeamWorkflowsConfig.objects.filter(team_id=team_id)
        .select_related("team__organization")
        .only(
            "email_sending_tier",
            "email_sending_tier_pinned",
            "email_sending_tier_demoted_at",
            "email_sending_suspended_at",
            "team__organization__has_active_subscription",
            "team__organization__customer_trust_scores",
        )
        .first()
    )
    if (
        config is None
        or config.email_sending_tier_pinned
        or config.email_sending_tier_demoted_at is not None
        or config.email_sending_suspended_at is not None
        or trusted_floor_tier(AccountTrust.from_organization(config.team.organization)) <= config.email_sending_tier
    ):
        return None

    decisions = recompute_email_sending_tiers(team_ids=[team_id], only_reasons=frozenset({"trusted_account"}))
    if not any(decision.changed for decision in decisions):
        return None
    reload_team_workflows_config_on_workers(team_id)
    return decisions[0]
