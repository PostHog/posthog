import time
import hashlib
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from itertools import batched

from django.conf import settings
from django.db import close_old_connections
from django.db.models import Count, Exists, OuterRef, QuerySet
from django.utils import timezone

import structlog
import posthoganalytics
from prometheus_client import Gauge
from temporalio import activity
from temporalio.converter import value_to_type
from temporalio.exceptions import ApplicationError

from posthog.clickhouse.client.execute import KillSwitchLevel, get_kill_switch_level
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.dataclasses import frozen
from posthog.email import EmailMessage, is_email_available
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.metrics import pushed_metrics_registry
from posthog.models import Team
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_notification_lock import GovernedSetting, notification_locks_for_users
from posthog.models.user import User
from posthog.sync import database_sync_to_async
from posthog.tasks.email import NotificationSetting, NotificationSettingType, should_send_notification
from posthog.temporal.common.digest import OrgBatchPageResult, paginate_index, paginate_keyset
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.token_bucket import BucketDecision, Budget, consume
from posthog.user_permissions import UserPermissions

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.web_analytics.backend import weekly_digest, weekly_digest_batch, weekly_digest_snapshots
from products.web_analytics.backend.models import WebAnalyticsVisit
from products.web_analytics.backend.recap import recap_url_for_team
from products.web_analytics.backend.temporal.weekly_digest.types import (
    WA_DIGEST_EMAIL_UNAVAILABLE_TYPE,
    DigestBatchInput,
    DigestBatchResult,
    OrgBatchPageInput,
    OrgDigestCounts,
    SendTestDigestInput,
    WAWeeklyDigestInput,
)

logger = structlog.get_logger(__name__)

_DIGEST_SETTING: NotificationSettingType = NotificationSetting.WEB_ANALYTICS_WEEKLY_DIGEST.value
CAPACITY_RETRY_BUDGET_SECONDS = 600
PARITY_MAX_TEAMS = 10
ELIGIBILITY_CHECK_FAILED = "eligibility_check_failed"
EMAIL_RATE_KEY = "wa_digest_email_rate"
EMAIL_BURST = 500
PACING_WAIT_SLICE_SECONDS = 60
AUDIENCE_VISIT_LOOKBACK_DAYS = 90
AUDIENCE_VISIT_USER_BATCH_SIZE = 500


def _get_org_queryset_for_digest(input: WAWeeklyDigestInput) -> tuple[QuerySet[Organization], datetime | None]:
    qs = Organization.objects.all()
    cutoff = None
    if input.active_since_days is not None and input.active_since_days > 0:
        cutoff = timezone.now() - timedelta(days=input.active_since_days)
        qs = qs.filter(
            Exists(
                OrganizationMembership.objects.filter(
                    organization_id=OuterRef("id"),
                    user__last_login__gte=cutoff,
                )
            )
        )
    return qs, cutoff


def _get_org_batch_page(input: OrgBatchPageInput) -> OrgBatchPageResult:
    """Raises non-retryable `ApplicationError` when email is globally unavailable
    — per-org skips would silently absorb the outage.
    """
    close_old_connections()

    kill_switch_level = get_kill_switch_level()
    if kill_switch_level != KillSwitchLevel.OFF:
        logger.info(
            "skipping wa weekly digest due to clickhouse kill switch",
            kill_switch_level=kill_switch_level.value,
        )
        return OrgBatchPageResult(batches=[], cursor=None)

    if not is_email_available(with_absolute_urls=True):
        raise ApplicationError(
            "WA weekly digest: email service is unavailable",
            type=WA_DIGEST_EMAIL_UNAVAILABLE_TYPE,
            non_retryable=True,
        )

    workflow_input = input.workflow_input
    cutoff: datetime | None = None

    if input.cursor is None and not workflow_input.dry_run:
        try:
            weekly_digest_snapshots.delete_expired_snapshots()
        except Exception as e:
            logger.warning("WA digest could not delete expired snapshots", error=str(e))
            capture_exception(e)

    if workflow_input.org_ids:
        page_org_ids, next_cursor = paginate_index(list(workflow_input.org_ids), input.cursor, input.page_size)
        source = "configured"
    else:
        qs, cutoff = _get_org_queryset_for_digest(workflow_input)
        page_org_ids, next_cursor = paginate_keyset(qs, input.cursor, input.page_size)
        source = "keyset"

    batch_size = workflow_input.fast_path_batch_size if workflow_input.use_batch_path else workflow_input.batch_size
    batches = [list(b) for b in batched(page_org_ids, batch_size, strict=False)]
    logger.info(
        "wa digest org batch page",
        source=source,
        count=len(page_org_ids),
        batch_count=len(batches),
        batch_size=batch_size,
        use_batch_path=workflow_input.use_batch_path,
        cursor=input.cursor,
        next_cursor=next_cursor,
        active_since_days=workflow_input.active_since_days,
        cutoff=cutoff.isoformat() if cutoff else None,
    )
    return OrgBatchPageResult(batches=batches, cursor=next_cursor)


@activity.defn(name="wa-digest-get-org-batch-page")
async def get_org_batch_page(input: OrgBatchPageInput) -> OrgBatchPageResult:
    return await database_sync_to_async(_get_org_batch_page, thread_sensitive=False)(input)


class ParityOutcome(StrEnum):
    MATCHED = "matched"
    MISMATCHED = "mismatched"
    SKIPPED = "skipped"
    ERROR = "error"


_PARITY_FIELDS = (
    "visitors",
    "pageviews",
    "sessions",
    "bounce_rate",
    "avg_session_duration",
    "top_pages",
    "top_sources",
)


def _parity_sample(team_ids: Iterable[int], rate: float, date_suffix: str) -> list[int]:
    sampled = [
        team_id
        for team_id in sorted(team_ids)
        if int.from_bytes(hashlib.sha256(f"{team_id}:{date_suffix}".encode()).digest()[:8], "big") / 2**64 < rate
    ]
    return sampled[:PARITY_MAX_TEAMS]


def _check_parity(team: Team, fast_digest: dict) -> ParityOutcome:
    try:
        mode = ExecutionMode.CALCULATE_BLOCKING_ALWAYS
        runner_digest = {
            **weekly_digest.get_overview_for_team(team, execution_mode=mode, bypass_warehouse_access_control=True),
            "top_pages": weekly_digest.get_top_pages(team, execution_mode=mode, bypass_warehouse_access_control=True),
            "top_sources": weekly_digest.get_top_sources(
                team, execution_mode=mode, bypass_warehouse_access_control=True
            ),
        }
    except Exception as e:
        logger.warning("wa digest parity check failed", team_id=team.pk, error=str(e))
        capture_exception(e, {"team_id": team.pk})
        return ParityOutcome.ERROR

    if (runner_digest.get("date_from"), runner_digest.get("date_to")) != (
        fast_digest.get("date_from"),
        fast_digest.get("date_to"),
    ):
        return ParityOutcome.SKIPPED

    mismatches = [field for field in _PARITY_FIELDS if fast_digest.get(field) != runner_digest.get(field)]
    if not mismatches:
        return ParityOutcome.MATCHED
    logger.warning("wa digest parity mismatch", team_id=team.pk, mismatched_fields=mismatches)
    return ParityOutcome.MISMATCHED


def _check_parity_sample(
    fast_digests: dict[int, dict], teams_by_id: dict[int, Team], *, rate: float, date_suffix: str
) -> Counter[ParityOutcome]:
    return Counter(
        _check_parity(teams_by_id[team_id], fast_digests[team_id])
        for team_id in _parity_sample(fast_digests.keys(), rate, date_suffix)
    )


@frozen
class SendPacer:
    per_hour: int | None

    def wait(self) -> None:
        if self.per_hour is None:
            return
        budget = Budget(burst=EMAIL_BURST, per_hour=self.per_hour)
        while True:
            decision = consume(EMAIL_RATE_KEY, budget)
            if isinstance(decision, BucketDecision) and decision.allowed:
                return
            retry_after = decision.retry_after if isinstance(decision, BucketDecision) else PACING_WAIT_SLICE_SECONDS
            time.sleep(min(retry_after, PACING_WAIT_SLICE_SECONDS))


@frozen
class _DigestRecipient:
    user: User
    enabled_team_ids: list[int]
    disabled_team_names: list[str]
    auto_selected_team_id: int | None = None


def _accessible_teams(
    user: User, org: Organization, membership: OrganizationMembership, teams: Iterable[Team]
) -> list[Team]:
    user_perms = UserPermissions(user)
    member_teams = [
        team
        for team in teams
        if user_perms.team(team).effective_membership_level_for_parent_membership(org, membership) is not None
    ]
    subject = Subject(user_id=user.pk)
    allowed = authorization.check(
        [
            CheckRequest(
                resource=Resource(type=ResourceType.WEB_ANALYTICS, project_id=team.pk),
                action=Action.VIEW,
                subject=subject,
            )
            for team in member_teams
        ]
    )
    return [team for team, team_allowed in zip(member_teams, allowed) if team_allowed]


def _split_by_setting(
    user: User, accessible_team_ids: list[int], teams_by_id: dict[int, Team], locks: dict[GovernedSetting, bool]
) -> tuple[list[int], list[str]]:
    enabled_team_ids: list[int] = []
    disabled_team_names: list[str] = []
    for team_id in accessible_team_ids:
        if should_send_notification(user, _DIGEST_SETTING, team_id, locks=locks):
            enabled_team_ids.append(team_id)
        else:
            disabled_team_names.append(teams_by_id[team_id].name)
    return enabled_team_ids, disabled_team_names


def _resolve_recipient(
    *,
    user: User,
    accessible_team_ids: list[int],
    teams_by_id: dict[int, Team],
    visitor_counts: dict[int, int] | None,
    visit_days: dict[int, int],
    locks: dict[GovernedSetting, bool],
) -> _DigestRecipient | None:
    if not accessible_team_ids:
        return None

    auto_selected_team_id = None
    if weekly_digest.needs_project_selection(user, org_team_ids=teams_by_id.keys()):
        if visitor_counts is None:
            return None
        auto_selected_team_id = weekly_digest.choose_project_for_user(
            user,
            {
                team_id: visitor_counts.get(team_id, 0)
                for team_id in accessible_team_ids
                if locks.get(GovernedSetting(setting=weekly_digest.DIGEST_PROJECT_SETTING_KEY, scope_id=str(team_id)))
                is not False
            },
            visit_days=visit_days,
            org_team_ids=teams_by_id.keys(),
        )

    enabled_team_ids, disabled_team_names = _split_by_setting(user, accessible_team_ids, teams_by_id, locks)
    if not enabled_team_ids:
        return None
    return _DigestRecipient(
        user=user,
        enabled_team_ids=enabled_team_ids,
        disabled_team_names=disabled_team_names,
        auto_selected_team_id=auto_selected_team_id,
    )


def _current_recipient(user_id: int, org: Organization, teams_by_id: dict[int, Team]) -> _DigestRecipient | None:
    membership = (
        OrganizationMembership.objects.select_related("user").filter(organization_id=org.id, user_id=user_id).first()
    )
    if membership is None or not membership.user.is_active:
        return None
    user = membership.user
    if weekly_digest.needs_project_selection(user, org_team_ids=teams_by_id.keys()):
        return None
    locks = notification_locks_for_users([user.id], organization_id=org.id).get(user.id, {})
    if not should_send_notification(user, _DIGEST_SETTING, locks=locks):
        return None
    accessible_team_ids = [team.id for team in _accessible_teams(user, org, membership, teams_by_id.values())]
    enabled_team_ids, disabled_team_names = _split_by_setting(user, accessible_team_ids, teams_by_id, locks)
    if not enabled_team_ids:
        return None
    return _DigestRecipient(user=user, enabled_team_ids=enabled_team_ids, disabled_team_names=disabled_team_names)


def _send_digest_email(
    *,
    user: User,
    org: Organization,
    sections: list[dict],
    disabled_team_names: list[str],
    unavailable_team_names: list[str],
    date_suffix: str,
    test: bool = False,
) -> bool:
    """`test=True` forces a unique campaign_key so dedupe never blocks delivery, and raises send errors."""
    sections = sorted(sections, key=lambda d: d.get("visitors", {}).get("current", 0), reverse=True)
    recap_enabled = _is_user_recap_enabled(user, str(org.id))
    if recap_enabled:
        for section in sections:
            section["recap_url"] = recap_url_for_team(
                section["team"], utm_source="web_analytics_weekly_digest", utm_medium="email"
            )

    campaign_key = f"web_analytics_weekly_digest_{org.id}_{user.uuid}_{date_suffix}"
    if test:
        campaign_key = f"{campaign_key}_test_{int(timezone.now().timestamp())}"

    try:
        message = EmailMessage(
            campaign_key=campaign_key,
            subject=f"Web analytics weekly digest for {org.name}",
            template_name="web_analytics_weekly_digest",
            template_context={
                "organization": org,
                "project_sections": sections,
                "disabled_project_names": disabled_team_names,
                "unavailable_project_names": unavailable_team_names,
                "recap_enabled": recap_enabled,
                "settings_url": f"{settings.SITE_URL}/settings/user-notifications?highlight=wa-weekly-digest",
            },
        )
        message.add_user_recipient(user)
        message.send()
    except Exception as e:
        if test:
            raise
        logger.warning(
            "failed to send wa digest email",
            org_id=str(org.id),
            user_id=str(user.uuid),
            error=str(e),
        )
        capture_exception(e, {"org_id": str(org.id), "user_id": str(user.uuid)})
        return False

    return True


def _audience_visit_days(
    memberships: Iterable[OrganizationMembership], team_ids: Collection[int]
) -> dict[int, dict[int, int]]:
    org_team_keys = {str(team_id) for team_id in team_ids}
    active_users = [m.user for m in memberships if m.user.is_active]
    audience: dict[int, dict[int, int]] = {
        user.id: {}
        for user in active_users
        if org_team_keys
        & ((user.partial_notification_settings or {}).get(weekly_digest.DIGEST_PROJECT_SETTING_KEY) or {}).keys()
    }
    visit_cutoff = timezone.now().date() - timedelta(days=AUDIENCE_VISIT_LOOKBACK_DAYS)
    unselected_user_ids = [user.id for user in active_users if user.id not in audience]
    for user_ids in batched(unselected_user_ids, AUDIENCE_VISIT_USER_BATCH_SIZE, strict=False):
        visit_rows = (
            WebAnalyticsVisit.objects.unscoped()
            .filter(team_id__in=team_ids, user_id__in=user_ids, visit_date__gte=visit_cutoff)
            .values("user_id", "team_id")
            .annotate(visit_days=Count("id"))
            .values_list("user_id", "team_id", "visit_days")
        )
        for user_id, team_id, visit_days in visit_rows:
            audience.setdefault(user_id, {})[team_id] = visit_days
    return audience


def _is_user_recap_enabled(user: User, org_id: str) -> bool:
    try:
        return bool(
            posthoganalytics.feature_enabled(
                "web-analytics-recap",
                distinct_id=str(user.distinct_id),
                groups={"organization": org_id},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )
    except Exception as e:
        logger.warning(
            "wa digest: flag eval failed, treating user as not enabled",
            flag_key="web-analytics-recap",
            user_id=str(user.uuid),
            org_id=org_id,
            error=str(e),
        )
        capture_exception(e, {"user_id": str(user.uuid), "org_id": org_id})
        return False


@frozen
class _OrgPlan:
    org: Organization
    teams_by_id: dict[int, Team]
    subscribed_memberships: list[OrganizationMembership]
    locks_by_user: dict[int, dict[GovernedSetting, bool]]
    accessible_team_ids_by_user: dict[int, list[int]]
    visit_days_by_user: dict[int, dict[int, int]]
    skipped_optout: int

    @property
    def accessible_team_ids(self) -> set[int]:
        return {team_id for team_ids in self.accessible_team_ids_by_user.values() for team_id in team_ids}


@frozen
class _ResolvedOrg:
    plan: _OrgPlan
    recipients: list[_DigestRecipient]
    skipped_no_data: int
    needed_team_ids: frozenset[int]
    zero_traffic_team_ids: frozenset[int]


def _plan_org(org_id: str) -> _OrgPlan | OrgDigestCounts:
    counts = OrgDigestCounts()

    try:
        org = Organization.objects.get(id=org_id)
    except Organization.DoesNotExist:
        logger.warning("Organization not found for WA weekly digest", org_id=org_id)
        counts.skipped_reason = "org_not_found"
        return counts

    teams_by_id = {team.id: team for team in org.teams.all()}
    if not teams_by_id:
        counts.skipped_reason = "no_teams"
        return counts

    memberships = list(OrganizationMembership.objects.prefetch_related("user").filter(organization_id=org.id))
    visit_days_by_user = _audience_visit_days(memberships, teams_by_id.keys())
    targeted_memberships = [m for m in memberships if m.user_id in visit_days_by_user]
    if not targeted_memberships:
        counts.skipped_reason = "no_targeted_memberships"
        return counts

    locks_by_user = notification_locks_for_users([m.user_id for m in targeted_memberships], organization_id=org.id)
    subscribed_memberships = [
        m
        for m in targeted_memberships
        if should_send_notification(m.user, _DIGEST_SETTING, locks=locks_by_user.get(m.user_id, {}))
    ]
    counts.skipped_optout = len(targeted_memberships) - len(subscribed_memberships)
    if not subscribed_memberships:
        return counts

    return _OrgPlan(
        org=org,
        teams_by_id=teams_by_id,
        subscribed_memberships=subscribed_memberships,
        locks_by_user=locks_by_user,
        accessible_team_ids_by_user={
            m.user_id: [team.id for team in _accessible_teams(m.user, org, m, teams_by_id.values())]
            for m in subscribed_memberships
        },
        visit_days_by_user=visit_days_by_user,
        skipped_optout=counts.skipped_optout,
    )


def _resolve_org(
    plan: _OrgPlan,
    visitor_counts: dict[int, int] | None,
    retry_budget: weekly_digest.CapacityRetryBudget | None,
) -> _ResolvedOrg:
    ranking_counts = None
    if visitor_counts is not None:
        ranked_team_ids = {
            team_id
            for m in plan.subscribed_memberships
            if weekly_digest.needs_project_selection(m.user, org_team_ids=plan.teams_by_id.keys())
            for team_id in plan.accessible_team_ids_by_user[m.user_id]
        }
        ranking_counts = weekly_digest.ranking_visitor_counts(
            [plan.teams_by_id[team_id] for team_id in ranked_team_ids], visitor_counts, retry_budget
        )
    recipients: list[_DigestRecipient] = []
    skipped_no_data = 0
    for membership in plan.subscribed_memberships:
        recipient = _resolve_recipient(
            user=membership.user,
            accessible_team_ids=plan.accessible_team_ids_by_user[membership.user_id],
            teams_by_id=plan.teams_by_id,
            visitor_counts=ranking_counts,
            visit_days=plan.visit_days_by_user[membership.user_id],
            locks=plan.locks_by_user.get(membership.user_id, {}),
        )
        if recipient is None:
            skipped_no_data += 1
        else:
            recipients.append(recipient)
    needed_team_ids = frozenset(team_id for recipient in recipients for team_id in recipient.enabled_team_ids)
    return _ResolvedOrg(
        plan=plan,
        recipients=recipients,
        skipped_no_data=skipped_no_data,
        needed_team_ids=needed_team_ids,
        zero_traffic_team_ids=needed_team_ids - visitor_counts.keys() if visitor_counts is not None else frozenset(),
    )


def _deliver_org(
    resolved: _ResolvedOrg, digests: dict[int, dict], *, date_suffix: str, dry_run: bool, pacer: SendPacer | None
) -> OrgDigestCounts:
    plan = resolved.plan
    needed_team_ids = resolved.needed_team_ids
    counts = OrgDigestCounts(
        skipped_optout=plan.skipped_optout,
        skipped_no_data=resolved.skipped_no_data,
        team_count=len(needed_team_ids & digests.keys()),
        teams_failed=len(needed_team_ids - digests.keys()),
        teams_zero_traffic=len(resolved.zero_traffic_team_ids),
        teams_not_needed=len(plan.teams_by_id) - len(needed_team_ids),
    )

    send_start = time.monotonic()
    for planned in resolved.recipients:
        recipient: _DigestRecipient | None = planned
        if not dry_run:
            auto_selected_team_id = planned.auto_selected_team_id
            if auto_selected_team_id is not None and auto_selected_team_id in digests:
                weekly_digest.save_project_selection(
                    planned.user, auto_selected_team_id, org_team_ids=plan.teams_by_id.keys()
                )
            if pacer is not None:
                pacer.wait()
            recipient = _current_recipient(planned.user.pk, plan.org, plan.teams_by_id)
        sections = (
            [digests[team_id] for team_id in recipient.enabled_team_ids if team_id in digests]
            if recipient is not None
            else []
        )
        if recipient is None or not sections:
            counts.skipped_no_data += 1
            continue
        if dry_run:
            counts.sent += 1
            continue
        sent = _send_digest_email(
            user=recipient.user,
            org=plan.org,
            sections=sections,
            disabled_team_names=recipient.disabled_team_names,
            unavailable_team_names=[
                plan.teams_by_id[team_id].name for team_id in recipient.enabled_team_ids if team_id not in digests
            ],
            date_suffix=date_suffix,
        )
        if sent:
            counts.sent += 1
        else:
            counts.failed += 1
    counts.send_duration = time.monotonic() - send_start
    return counts


def _log_org_counts(org_id: str, counts: OrgDigestCounts, *, teams_in_org: int) -> None:
    logger.info(
        "Sent WA weekly digest for org",
        org_id=org_id,
        sent_count=counts.sent,
        skipped_optout=counts.skipped_optout,
        skipped_no_data=counts.skipped_no_data,
        failed=counts.failed,
        team_count=counts.team_count,
        teams_failed=counts.teams_failed,
        teams_in_org=teams_in_org,
        teams_not_needed=counts.teams_not_needed,
        teams_zero_traffic=counts.teams_zero_traffic,
    )


def _build_and_send_for_org(
    org_id: str,
    dry_run: bool = False,
    retry_budget: weekly_digest.CapacityRetryBudget | None = None,
    pacer: SendPacer | None = None,
    build_with_traffic: Callable[[Team], dict] | None = None,
) -> OrgDigestCounts:
    close_old_connections()

    plan = _plan_org(org_id)
    if isinstance(plan, OrgDigestCounts):
        return plan

    build_start = time.monotonic()
    resolved = _resolve_org(plan, _org_visitor_counts(plan, retry_budget), retry_budget)
    build = weekly_digest.build_team_digests(
        [plan.teams_by_id[team_id] for team_id in resolved.needed_team_ids],
        zero_traffic_team_ids=resolved.zero_traffic_team_ids,
        probe_sessions=False,
        retry_budget=retry_budget,
        build_with_traffic=build_with_traffic,
    )
    build_duration = time.monotonic() - build_start

    counts = _deliver_org(resolved, build.digests, date_suffix=_date_suffix(), dry_run=dry_run, pacer=pacer)
    counts.build_duration = build_duration
    counts.teams_runner = len(resolved.needed_team_ids - resolved.zero_traffic_team_ids)
    _log_org_counts(org_id, counts, teams_in_org=len(plan.teams_by_id))
    return counts


def _date_suffix() -> str:
    return timezone.now().strftime("%Y-%W")


def _add_org_counts(totals: DigestBatchResult, counts: OrgDigestCounts) -> None:
    if counts.skipped_reason is not None:
        totals.orgs_skipped += 1
        return
    totals.orgs_processed += 1
    totals.emails_sent += counts.sent
    totals.emails_skipped_optout += counts.skipped_optout
    totals.emails_skipped_no_data += counts.skipped_no_data
    totals.emails_failed += counts.failed
    totals.teams_failed += counts.teams_failed
    totals.teams_runner += counts.teams_runner
    totals.teams_zero_traffic += counts.teams_zero_traffic
    totals.teams_not_needed += counts.teams_not_needed
    totals.build_duration += counts.build_duration
    totals.send_duration += counts.send_duration


def _snapshot_builder(input: DigestBatchInput) -> Callable[[Team], dict] | None:
    if input.snapshot_anchor is None:
        return None
    return partial(
        weekly_digest_snapshots.build_team_digest_with_snapshot,
        anchor=datetime.fromisoformat(input.snapshot_anchor),
        persist=not input.dry_run,
    )


def _run_wa_digest_batch(input: DigestBatchInput) -> DigestBatchResult:
    close_old_connections()

    tag_queries(
        product=Product.WEB_ANALYTICS,
        feature=Feature.DIGEST,
        name="wa_weekly_digest",
    )

    totals = DigestBatchResult(batch_size=len(input.org_ids))
    retry_budget = weekly_digest.CapacityRetryBudget(seconds_left=CAPACITY_RETRY_BUDGET_SECONDS)
    pacer = SendPacer(per_hour=input.emails_per_hour)
    build_with_traffic = _snapshot_builder(input)

    if input.use_batch_path:
        _run_fast_path(
            input,
            totals,
            retry_budget=retry_budget,
            pacer=pacer,
            build_with_traffic=build_with_traffic,
        )
    else:
        for org_id in input.org_ids:
            try:
                org_counts = _build_and_send_for_org(
                    org_id,
                    dry_run=input.dry_run,
                    retry_budget=retry_budget,
                    pacer=pacer,
                    build_with_traffic=build_with_traffic,
                )
            except Exception as e:
                _log_org_failure(org_id, e)
                totals.orgs_failed += 1
                continue
            _add_org_counts(totals, org_counts)

    return totals


def _log_org_failure(org_id: str, e: Exception) -> None:
    logger.exception("WA digest failed for org", org_id=org_id, error=str(e))
    capture_exception(e, {"org_id": org_id})


def _org_visitor_counts(
    plan: _OrgPlan, retry_budget: weekly_digest.CapacityRetryBudget | None
) -> dict[int, int] | None:
    try:
        return weekly_digest.with_capacity_retry(
            partial(weekly_digest.get_visitor_counts, plan.accessible_team_ids), retry_budget
        )
    except Exception as e:
        org_id = str(plan.org.id)
        logger.warning("wa digest visitor counts failed, building every needed project", org_id=org_id, error=str(e))
        capture_exception(e, {"org_id": org_id})
        return None


def _visitor_counts_for(
    plans: list[_OrgPlan], retry_budget: weekly_digest.CapacityRetryBudget
) -> list[tuple[_OrgPlan, dict[int, int] | None]]:
    team_ids = {team_id for plan in plans for team_id in plan.accessible_team_ids}
    try:
        visitor_counts = weekly_digest.with_capacity_retry(
            lambda: weekly_digest.get_visitor_counts(team_ids), retry_budget
        )
        return [(plan, visitor_counts) for plan in plans]
    except Exception as e:
        logger.warning("WA digest visitor counts failed for the batch, counting per org", error=str(e))
    return [(plan, _org_visitor_counts(plan, retry_budget)) for plan in plans]


def _run_fast_path(
    input: DigestBatchInput,
    totals: DigestBatchResult,
    *,
    retry_budget: weekly_digest.CapacityRetryBudget,
    pacer: SendPacer,
    build_with_traffic: Callable[[Team], dict] | None,
) -> None:
    plans: list[_OrgPlan] = []
    for org_id in input.org_ids:
        try:
            plan = _plan_org(org_id)
        except Exception as e:
            _log_org_failure(org_id, e)
            totals.orgs_failed += 1
            continue
        if isinstance(plan, OrgDigestCounts):
            _add_org_counts(totals, plan)
        else:
            plans.append(plan)

    build_start = time.monotonic()
    resolved_orgs: list[_ResolvedOrg] = []
    for plan, visitor_counts in _visitor_counts_for(plans, retry_budget):
        try:
            resolved_orgs.append(_resolve_org(plan, visitor_counts, retry_budget))
        except Exception as e:
            _log_org_failure(str(plan.org.id), e)
            totals.orgs_failed += 1

    teams_by_id = {
        team_id: resolved.plan.teams_by_id[team_id]
        for resolved in resolved_orgs
        for team_id in resolved.needed_team_ids
    }
    zero_traffic_team_ids = {team_id for resolved in resolved_orgs for team_id in resolved.zero_traffic_team_ids}
    ineligibility: Counter[str] = Counter()
    fast_teams: list[Team] = []
    runner_team_ids: set[int] = set()
    for team_id, team in teams_by_id.items():
        if team_id in zero_traffic_team_ids:
            continue
        try:
            reason: str | None = weekly_digest_batch.batch_eligibility(team)
        except Exception as e:
            logger.warning("WA digest could not check batch eligibility", team_id=team_id, error=str(e))
            capture_exception(e, {"team_id": team_id})
            reason = ELIGIBILITY_CHECK_FAILED
        if reason is None:
            fast_teams.append(team)
        else:
            ineligibility[reason] += 1
            runner_team_ids.add(team_id)

    batch = weekly_digest_batch.build_team_digests_batched(fast_teams, retry_budget=retry_budget)
    runner_team_ids |= {team.pk for team in batch.fallback_teams}
    date_suffix = _date_suffix()
    parity = _check_parity_sample(batch.digests, teams_by_id, rate=input.parity_sample_rate, date_suffix=date_suffix)

    digests: dict[int, dict] = dict(batch.digests)
    unbatched_team_ids = runner_team_ids | zero_traffic_team_ids
    for resolved in resolved_orgs:
        org_team_ids = resolved.needed_team_ids & unbatched_team_ids
        if not org_team_ids:
            continue
        try:
            build = weekly_digest.build_team_digests(
                [teams_by_id[team_id] for team_id in org_team_ids],
                zero_traffic_team_ids=zero_traffic_team_ids,
                probe_sessions=False,
                retry_budget=retry_budget,
                build_with_traffic=build_with_traffic,
            )
        except Exception as e:
            if not resolved.needed_team_ids & digests.keys():
                _log_org_failure(str(resolved.plan.org.id), e)
            continue
        digests.update(build.digests)
    totals.build_duration += time.monotonic() - build_start

    totals.teams_fast_path += len(batch.digests)
    totals.teams_runner += len(runner_team_ids)
    totals.teams_fallback += len(batch.fallback_teams)
    totals.parity_checked += parity[ParityOutcome.MATCHED] + parity[ParityOutcome.MISMATCHED]
    totals.parity_mismatched += parity[ParityOutcome.MISMATCHED]
    totals.parity_skipped += parity[ParityOutcome.SKIPPED]
    totals.parity_errors += parity[ParityOutcome.ERROR]

    for resolved in resolved_orgs:
        org_id = str(resolved.plan.org.id)
        if resolved.needed_team_ids and not resolved.needed_team_ids & digests.keys():
            totals.orgs_failed += 1
            continue
        try:
            counts = _deliver_org(resolved, digests, date_suffix=date_suffix, dry_run=input.dry_run, pacer=pacer)
        except Exception as e:
            _log_org_failure(org_id, e)
            totals.orgs_failed += 1
            continue
        _log_org_counts(org_id, counts, teams_in_org=len(resolved.plan.teams_by_id))
        _add_org_counts(totals, counts)

    logger.info(
        "WA digest fast path batch",
        orgs=len(input.org_ids),
        teams_fast_path=len(batch.digests),
        teams_runner=len(runner_team_ids),
        teams_zero_traffic=len(zero_traffic_team_ids),
        teams_fallback=len(batch.fallback_teams),
        teams_failed_in_batch=len(batch.failed_teams),
        ineligibility=dict(ineligibility),
        parity={outcome.value: count for outcome, count in parity.items()},
    )


@activity.defn(name="wa-digest-run-batch")
async def run_wa_digest_batch(input: DigestBatchInput) -> DigestBatchResult:
    """Per-org failures are isolated (logged and counted) so one bad org never poisons the batch."""
    async with Heartbeater():
        return await database_sync_to_async(_run_wa_digest_batch, thread_sensitive=False)(input)


def _push_wa_digest_metrics(totals: DigestBatchResult, success: bool) -> None:
    if not settings.PROM_PUSHGATEWAY_ADDRESS:
        return

    try:
        with pushed_metrics_registry("wa_weekly_digest") as registry:
            duration_gauge = Gauge(
                "posthog_wa_digest_duration_seconds",
                "Time spent in each phase of the WA weekly digest run (work time, summed across concurrent batches — not wall-clock)",
                labelnames=["phase"],
                registry=registry,
            )
            for phase, value in [
                ("build", totals.build_duration),
                ("send", totals.send_duration),
                ("cumulative", totals.total_duration),
            ]:
                duration_gauge.labels(phase=phase).set(value)

            orgs_gauge = Gauge(
                "posthog_wa_digest_orgs",
                "Org outcomes for a WA weekly digest run",
                labelnames=["outcome"],
                registry=registry,
            )
            for outcome, value in [
                ("total", totals.batch_size),
                ("processed", totals.orgs_processed),
                ("skipped", totals.orgs_skipped),
                ("failed", totals.orgs_failed),
            ]:
                orgs_gauge.labels(outcome=outcome).set(value)

            emails_gauge = Gauge(
                "posthog_wa_digest_emails",
                "Email outcomes for a WA weekly digest run",
                labelnames=["outcome"],
                registry=registry,
            )
            for outcome, value in [
                ("sent", totals.emails_sent),
                ("skipped_optout", totals.emails_skipped_optout),
                ("skipped_no_data", totals.emails_skipped_no_data),
                ("failed", totals.emails_failed),
            ]:
                emails_gauge.labels(outcome=outcome).set(value)

            teams_gauge = Gauge(
                "posthog_wa_digest_teams",
                "Project sections in a WA weekly digest run, by how they were built",
                labelnames=["path"],
                registry=registry,
            )
            for path, value in [
                ("fast_path", totals.teams_fast_path),
                ("runner", totals.teams_runner),
                ("zero_traffic", totals.teams_zero_traffic),
                ("not_needed", totals.teams_not_needed),
                ("fallback", totals.teams_fallback),
                ("failed", totals.teams_failed),
            ]:
                teams_gauge.labels(path=path).set(value)

            parity_gauge = Gauge(
                "posthog_wa_digest_parity",
                "Fast-path sections compared with the runners in a WA weekly digest run",
                labelnames=["outcome"],
                registry=registry,
            )
            for outcome, value in [
                ("checked", totals.parity_checked),
                ("mismatched", totals.parity_mismatched),
                ("skipped", totals.parity_skipped),
                ("error", totals.parity_errors),
            ]:
                parity_gauge.labels(outcome=outcome).set(value)

            Gauge(
                "posthog_wa_digest_wall_clock_seconds",
                "Wall-clock duration of the WA weekly digest run",
                registry=registry,
            ).set(totals.wall_clock_duration)

            success_gauge = Gauge(
                "posthog_wa_digest_success",
                "1 if the WA weekly digest run completed within failure threshold, else 0",
                registry=registry,
            )
            success_gauge.set(1 if success else 0)

            failure_rate_gauge = Gauge(
                "posthog_wa_digest_failure_rate",
                "Fraction of orgs whose processing raised an exception in the WA weekly digest",
                registry=registry,
            )
            failure_rate_gauge.set(totals.failure_rate)

            last_run_gauge = Gauge(
                "posthog_wa_digest_last_run_timestamp",
                "Unix timestamp of the most recent WA weekly digest run",
                registry=registry,
            )
            last_run_gauge.set(time.time())
    except Exception as e:
        logger.warning("Failed to push WA digest metrics to Pushgateway", error=str(e))
        capture_exception(e)


@activity.defn(name="wa-digest-push-metrics")
async def push_wa_digest_metrics_activity(totals_dict: dict, success: bool) -> None:
    totals = value_to_type(DigestBatchResult, totals_dict)
    await database_sync_to_async(_push_wa_digest_metrics, thread_sensitive=False)(totals, success)


def _send_test_digest(email: str, team_id: int | None = None) -> None:
    """The recipient is the matched user's stored email, never the input string,
    so this cannot be used to redirect a team's data to an arbitrary inbox.
    """
    close_old_connections()

    if not is_email_available(with_absolute_urls=True):
        raise RuntimeError("Email is not available — check the EMAIL_HOST environment variable")

    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if not user:
        raise ValueError(f"No active user found with email {email}")

    date_suffix = timezone.now().strftime("%Y-%W")

    if team_id is not None:
        team = Team.objects.select_related("organization").filter(id=team_id).first()
        if not team:
            raise ValueError(f"Team {team_id} not found")

        membership = OrganizationMembership.objects.filter(
            organization_id=team.organization_id,
            user_id=user.id,
        ).first()
        if not membership:
            raise PermissionError(f"User {email} is not a member of the organization that owns team {team_id}")

        if not _send_test_digest_for_org(
            user=user, org=team.organization, membership=membership, teams=[team], date_suffix=date_suffix
        ):
            raise PermissionError(f"User {email} does not have access to team {team_id}")

        logger.info(
            "Sent test WA digest",
            mode="single_team",
            team_id=team_id,
            team_name=team.name,
            email=email,
        )
        return

    memberships = list(OrganizationMembership.objects.select_related("organization").filter(user_id=user.id))
    if not memberships:
        raise ValueError(f"User {email} has no organization memberships")

    sent_count = 0
    for membership in memberships:
        org = membership.organization
        if _send_test_digest_for_org(
            user=user,
            org=org,
            membership=membership,
            teams=Team.objects.filter(organization_id=org.id),
            date_suffix=date_suffix,
        ):
            sent_count += 1

    if sent_count == 0:
        raise PermissionError(f"User {email} has no accessible teams in any of their organizations")

    logger.info(
        "Sent test WA digest",
        mode="full_user_digest",
        email=email,
        emails_sent=sent_count,
    )


def _send_test_digest_for_org(
    *,
    user: User,
    org: Organization,
    membership: OrganizationMembership,
    teams: Iterable[Team],
    date_suffix: str,
) -> bool:
    accessible_teams = _accessible_teams(user, org, membership, teams)
    if not accessible_teams:
        return False
    # No user runs these queries. Only the teams that the recipient can access are built.
    sections = [
        weekly_digest.build_team_digest(team, bypass_warehouse_access_control=True) for team in accessible_teams
    ]
    _send_digest_email(
        user=user,
        org=org,
        sections=sections,
        disabled_team_names=[],
        unavailable_team_names=[],
        date_suffix=date_suffix,
        test=True,
    )
    return True


@activity.defn(name="wa-digest-send-test")
async def send_test_wa_digest(input: SendTestDigestInput) -> None:
    await database_sync_to_async(_send_test_digest, thread_sensitive=False)(input.email, input.team_id)
