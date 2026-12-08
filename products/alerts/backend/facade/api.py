"""Facade for insight alerts.

Reads and writes other products need on the insight-alert model, in ids and plain values.
Destination configuration lives in `facade.destinations`, email in `facade.email`, the
lifecycle machine in `facade.lifecycle`, and scheduling math in `facade.scheduling`.
"""

import uuid
from collections.abc import Collection, Iterable, Iterator
from copy import copy as shallow_copy
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, Literal
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q, QuerySet
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.event_usage import AnalyticsProps
from posthog.exceptions_capture import capture_exception
from posthog.models.activity_logging.model_activity import ActingUserContext
from posthog.models.team import Team
from posthog.models.user import User
from posthog.schema_enums import AlertState, NodeKind
from posthog.user_permissions import UserPermissions
from posthog.utils import relative_date_parse

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.alerts.backend import investigation_row_detach, platform_subscribers
from products.alerts.backend.facade import contracts
from products.alerts.backend.forecast.access import forecast_detector_access_error
from products.alerts.backend.forecast.rules import forecast_rule
from products.alerts.backend.insight_alert_state_machine import apply_snooze
from products.alerts.backend.judge.contract import (
    DETECTOR_PAUSED_ERROR_CODES,
    DETECTOR_UNAVAILABLE_ERROR_CODES,
    FORECAST_DETECTOR_PAUSED_ERROR_CODE,
    FORECAST_DETECTOR_REJECTED_ERROR_CODE,
    FORECAST_DETECTOR_UNAVAILABLE_ERROR_CODE,
    FORECAST_DETECTOR_UNAVAILABLE_MESSAGE,
    LLM_DETECTOR_PAUSED_ERROR_CODE,
    LLM_DETECTOR_UNAVAILABLE_ERROR_CODE,
    LLM_DETECTOR_UNAVAILABLE_MESSAGE,
    MAX_CONCURRENT_MODEL_CALLS,
    MAX_PROMPT_POINTS,
    UNAVAILABLE_ERRORS_BY_NAME,
    ForecastDetectorPausedError,
    ForecastDetectorUnavailableError,
    LLMDetectorError,
    LLMDetectorMisconfiguredError,
    LLMDetectorPausedError,
    LLMDetectorUnavailableError,
)
from products.alerts.backend.judge.executor import LLM_EVALUATE_EXECUTOR
from products.alerts.backend.llm_detector_limits import (
    LLMAlertRefusal,
    LLMAlertWrite,
    admit_llm_alert_write,
    calls_ai_gateway,
    is_llm_detector_config,
    llm_detector_access_error,
)
from products.alerts.backend.logic.destinations import retire_alert_hog_functions
from products.alerts.backend.models.alert import (
    METRICS_INSIGHT_QUERY_FILTER,
    AlertCheck,
    AlertConfiguration,
    AlertSubscription,
)
from products.alerts.backend.platform_hooks import key_scopes_lack_metrics
from products.alerts.backend.platform_insight_alert import interval_of, rowless_insight_alert_view
from products.alerts_platform.backend.facade.api import (
    configuration_team_id,
    count_configurations,
    enabled_native_configurations,
    list_configurations,
    owned_copies_by_legacy_id,
    rows_with_counted_copies,
    runtime_by_public_id,
    source_config_values,
    update_configuration,
)
from products.alerts_platform.backend.facade.contracts import (
    EnabledNativeConfiguration,
    InvalidPlatformAlertEdit,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import PlatformAlertOwner, PlatformAlertState
from products.product_analytics.backend.facade.api import (
    insights_including_soft_deleted_for_team,
    live_insight_ids_by_team,
)
from products.product_analytics.backend.facade.models import Insight

logger = structlog.get_logger(__name__)

SlackSnoozeOutcome = Literal["snoozed", "no_access", "disabled", "not_found", "invalid_until", "not_snoozable"]

# Mirrors the in-app SnoozeButton's DateFilter max — Slack's datetimepicker has no bounds of
# its own, so the cap has to live here.
SLACK_SNOOZE_MAX_DAYS = 31


def first_subscriber_id(*, team_id: int, alert_id: uuid.UUID) -> int | None:
    """One of the alert's subscribers, for a chart render or an investigation to run as. None when nobody subscribes."""
    return platform_subscribers.first_subscriber_id(team_id=team_id, alert_id=alert_id)


def remove_member_subscriptions(*, user_id: int, organization_id: uuid.UUID) -> int:
    """Unsubscribes a user who left an organization from its insight alerts, on the platform's copies
    too, and returns how many subscriptions they had."""
    return platform_subscribers.remove_member_subscriptions(user_id=user_id, organization_id=organization_id)


def get_alert_team_id(alert_id: uuid.UUID) -> int | None:
    """The team an alert belongs to, or None if no such alert exists.

    Lets callers outside this product (the Slack snooze-button handler) resolve an alert's team
    — to find its workspace integration, and for region-ownership routing — without importing
    the model directly.
    """
    # Slack webhook: no team context available yet — this lookup only resolves the team so the
    # caller can find the workspace integration; authorization is derived from the alert row in
    # snooze_alert_from_slack below, not from this lookup.
    # nosemgrep: idor-lookup-without-team
    team_id = AlertConfiguration.objects.filter(id=alert_id).values_list("team_id", flat=True).first()
    if team_id is not None:
        return team_id
    return configuration_team_id(public_id=alert_id, source_kind=SourceKind.INSIGHT)


def search_insight_alerts(
    *,
    project_id: int,
    query: str | None,
    access_control: UserAccessControl,
    limit: int,
    with_access_levels: bool = False,
    include_count: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Ranked full-text search over a project's insight alerts by name, in the result shape of core search.

    Each result's id is the alert's public id, and an alert the platform holds shows its settings and
    state from the platform. Without a query the alerts come in name order. `include_count=False`
    reports a total of 0.
    """
    # Deferred: `alert_search` reads the cutover module, which imports `posthog.tasks.alerts.utils`, and
    # that module imports this facade.
    from products.alerts.backend import alert_search  # noqa: PLC0415

    return alert_search.search_insight_alerts(
        project_id=project_id,
        query=query,
        access_control=access_control,
        limit=limit,
        with_access_levels=with_access_levels,
        include_count=include_count,
    )


def _insight_owned_rows() -> QuerySet[AlertConfiguration]:
    """Rows of the alerts the insight stack still owns. The platform holds the settings and state of an
    alert it owns, and the alert's row may not follow them, so its readers read the platform."""
    return AlertConfiguration.objects.exclude(owner=PlatformAlertOwner.PLATFORM)


def insight_ids_with_alerts(insight_ids: Collection[int]) -> set[int]:
    """Which of the given insights have at least one alert configured, with an insight row or without.

    Lets callers outside this product treat "an alert points at this insight" as a signal that
    something depends on it, without importing the model.
    """
    wanted = set(insight_ids)
    # Caller-supplied ids that are already team-scoped by the caller's own query; this only maps
    # ids to ids and returns no row data.
    # nosemgrep: idor-lookup-without-team
    rows = set(AlertConfiguration.objects.filter(insight_id__in=wanted).values_list("insight_id", flat=True))
    if not (rest := wanted - rows):
        return rows
    # nosemgrep: idor-lookup-without-team
    team_ids = set(Insight.objects_including_soft_deleted.filter(id__in=rest).values_list("team_id", flat=True))
    return rows | source_config_values(
        team_ids=team_ids, source_kind=SourceKind.INSIGHT, source_config_key="insight_id", values=rest
    )


def insight_alerts_prefetch(*, to_attr: str, insight_path: str = "") -> Prefetch:
    """A `Prefetch` loading each insight's alerts with the joins the alert serializer reads.

    `insight_path` is the relation from the queryset's model to the insight, such as `insight` for
    dashboard tiles, and stays empty for an insight queryset. The alerts land in a list on each
    insight's `to_attr`. The serializer emits each alert's threshold and subscribed users, so without
    the joins every alert in a response costs two more queries.
    """
    # Sets no team filter of its own: the prefetch is scoped by the queryset it is attached to, and an
    # alert always belongs to its insight's team.
    # nosemgrep: idor-lookup-without-team
    queryset = AlertConfiguration.objects.select_related("created_by", "threshold").prefetch_related("subscribed_users")
    lookup = f"{insight_path}__alertconfiguration_set" if insight_path else "alertconfiguration_set"
    return Prefetch(lookup, queryset=queryset, to_attr=to_attr)


def enabled_alerts_created_by(*, team_ids: Collection[int], user_id: int) -> list[contracts.CreatedAlert]:
    """The enabled alerts the user created in these teams on insights that are not deleted, with an
    insight row or without."""
    rows = (
        _insight_owned_rows()
        .filter(team_id__in=team_ids, created_by_id=user_id, enabled=True, insight__deleted=False)
        .values_list("id", "team_id", "name", "created_at")
    )
    held = enabled_native_configurations(
        team_ids=team_ids, source_kind=SourceKind.INSIGHT, created_by_id=user_id, owned_copies=True
    )
    live = _live_insights(held)
    return [
        *(
            contracts.CreatedAlert(id=alert_id, team_id=team_id, name=name, created_at=created_at)
            for alert_id, team_id, name, created_at in rows
        ),
        *(
            contracts.CreatedAlert(
                id=configuration.public_id,
                team_id=configuration.team_id,
                name=configuration.name,
                created_at=configuration.created_at,
            )
            for configuration in held
            if configuration.source_config.get("insight_id") in live.get(configuration.team_id, ())
        ),
    ]


def _live_insights(configurations: Collection[EnabledNativeConfiguration]) -> dict[int, set[int]]:
    """The ids of the insights these alerts watch that are not deleted, by team."""
    insight_ids = {
        insight_id
        for configuration in configurations
        if isinstance(insight_id := configuration.source_config.get("insight_id"), int)
    }
    return live_insight_ids_by_team(
        team_ids={configuration.team_id for configuration in configurations}, insight_ids=insight_ids
    )


def alert_inventory(*, team_id: int, recent_limit: int) -> contracts.AlertInventory:
    """How many insight alerts the team has and how many are enabled, with the newest `recent_limit`,
    with an insight row or without."""
    # Deferred: the cutover module imports `posthog.tasks.alerts.utils`, which imports this facade.
    from products.alerts.backend.platform_cutover import insight_state_of_platform  # noqa: PLC0415

    team_rows = _insight_owned_rows().filter(team_id=team_id)
    rows = team_rows.exclude(
        id__in=rows_with_counted_copies(
            team_id=team_id,
            source_kind=SourceKind.INSIGHT,
            legacy_configuration_ids=list(team_rows.values_list("id", flat=True)),
        )
    )
    enabled_row_ids = set(team_rows.filter(enabled=True).values_list("id", flat=True))
    enabled_row_ids -= rows_with_counted_copies(
        team_id=team_id, source_kind=SourceKind.INSIGHT, legacy_configuration_ids=enabled_row_ids, enabled_only=True
    )
    held = list_configurations(
        team_id=team_id,
        source_kinds=[SourceKind.INSIGHT.value],
        limit=recent_limit,
        offset=0,
        held_only=True,
    )
    enabled_held = count_configurations(
        team_id=team_id, source_kind=SourceKind.INSIGHT, held_only=True, enabled_only=True
    )
    runtime = runtime_by_public_id(
        team_id=team_id, public_ids=[view.destination_alert_id for view in held.configurations]
    )
    now = timezone.now()
    row_summaries = (
        contracts.AlertSummary(
            id=alert_id,
            name=name,
            enabled=enabled,
            state=AlertState(state),
            calculation_interval=calculation_interval,
            insight_id=insight_id,
            created_at=created_at,
        )
        for alert_id, name, enabled, state, calculation_interval, insight_id, created_at in rows.order_by(
            "-created_at"
        ).values_list("id", "name", "enabled", "state", "calculation_interval", "insight_id", "created_at")[
            :recent_limit
        ]
    )
    held_summaries = (
        contracts.AlertSummary(
            id=view.destination_alert_id,
            name=view.name,
            enabled=view.enabled,
            state=insight_state_of_platform(
                alert_runtime.state if alert_runtime is not None else PlatformAlertState.NOT_FIRING,
                snoozed_until=view.snooze_until,
                at=now,
            ),
            calculation_interval=interval_of(view.check_interval_minutes),
            insight_id=insight_id if isinstance(insight_id := view.source_config.get("insight_id"), int) else None,
            created_at=view.created_at,
        )
        for view in held.configurations
        for alert_runtime in [runtime.get(view.destination_alert_id)]
    )
    recent = sorted([*row_summaries, *held_summaries], key=lambda summary: summary.created_at, reverse=True)
    return contracts.AlertInventory(
        total_count=rows.count() + held.total,
        enabled_count=len(enabled_row_ids) + enabled_held,
        recent=tuple(recent[:recent_limit]),
    )


def insight_ids_with_enabled_alerts(*, team_id: int, insight_ids: Collection[int]) -> set[int]:
    """Which of the team's given insights have at least one enabled alert, in one query."""
    wanted = set(insight_ids)
    return set(
        _insight_owned_rows()
        .filter(team_id=team_id, insight_id__in=insight_ids, enabled=True)
        .values_list("insight_id", flat=True)
    ) | _platform_enabled_insight_ids(team_ids=[team_id], insight_ids=wanted)


def enabled_insight_alert_creator_ids(*, team_id: int, insight_id: int) -> set[int]:
    """The ids of the members whose enabled alerts watch the insight, with an insight row or without.
    Each alert evaluates the insight's query as its creator."""
    rows = (
        _insight_owned_rows()
        .filter(team_id=team_id, insight_id=insight_id, enabled=True, created_by_id__isnull=False)
        .values_list("created_by_id", flat=True)
    )
    held = enabled_native_configurations(
        team_ids=[team_id],
        source_kind=SourceKind.INSIGHT,
        source_config_key="insight_id",
        values=[insight_id],
        owned_copies=True,
    )
    return set(rows) | {configuration.created_by_id for configuration in held if configuration.created_by_id}


def enabled_alert_insight_ids(*, team_ids: Collection[int]) -> set[int]:
    """Insights of these teams with at least one enabled alert, in one query."""
    if not team_ids:
        return set()
    return set(
        _insight_owned_rows().filter(team_id__in=team_ids, enabled=True).values_list("insight_id", flat=True).distinct()
    ) | _platform_enabled_insight_ids(team_ids=team_ids)


def _platform_enabled_insight_ids(*, team_ids: Collection[int], insight_ids: Collection[int] | None = None) -> set[int]:
    """Insights with an enabled alert the platform owns, with or without an insight row. Whether an
    alert the platform owns is enabled is read from the platform, not from its row."""
    return {
        insight_id
        for configuration in enabled_native_configurations(
            team_ids=team_ids,
            source_kind=SourceKind.INSIGHT,
            source_config_key=None if insight_ids is None else "insight_id",
            values=() if insight_ids is None else insight_ids,
            owned_copies=True,
        )
        if isinstance(insight_id := configuration.source_config.get("insight_id"), int)
    }


def delete_insight_alerts(insight_ids: Collection[int]) -> None:
    """Delete the alerts pointing at the given insights.

    Call this inside the transaction that deletes or hides the insights themselves, so an
    insight can never come back without its alerts. Rows go one at a time rather than through a
    queryset delete, because a queryset delete never calls ``AlertConfiguration.delete()``, and
    ModelActivityMixin hangs its per-row activity logging off that override.

    The platform's alerts, with an insight row or without one, lose their copies and destinations in
    a workflow started after the transaction commits, because the platform resolves their open
    incidents first, which calls the providers, and a rollback cannot take a resolve back. The
    workflow retries each delete. An alert insight owns loses its destinations here.
    """
    # The alert rows are locked, in id order, before any destination is saved. The alert API's delete
    # locks the alert before its destinations too, so the two cannot deadlock on one alert.
    with transaction.atomic():
        # Caller-supplied ids that are already team-scoped by the caller's own query.
        # nosemgrep: idor-lookup-without-team
        alerts = list(
            AlertConfiguration.objects.select_for_update(of=("self",)).filter(insight_id__in=insight_ids).order_by("id")
        )
        for alert in alerts:
            if not alert.platform_owned:
                retire_alert_hog_functions(team_id=alert.team_id, alert_id=str(alert.id))
            alert.delete()
    # nosemgrep: idor-lookup-without-team
    insights_by_team: dict[int, list[int]] = {}
    for team_id, insight_id in Insight.objects_including_soft_deleted.filter(id__in=insight_ids).values_list(
        "team_id", "id"
    ):
        insights_by_team.setdefault(team_id, []).append(insight_id)
    transaction.on_commit(lambda: _start_native_cleanup(insights_by_team))


def _start_native_cleanup(insights_by_team: dict[int, list[int]]) -> None:
    # Deferred, so the Temporal client stays off this facade's import graph.
    from products.alerts.backend.platform_native_cleanup import start_native_cleanup  # noqa: PLC0415

    start_native_cleanup(insights_by_team)


def snooze_alert_from_slack(
    alert_id: uuid.UUID, *, user: User, duration: str | None = None, until: datetime | None = None
) -> SlackSnoozeOutcome:
    """Snooze an alert on behalf of a Slack snooze interaction.

    Takes exactly one of ``duration`` (a preset token like ``"1d"``, resolved with the same
    ``relative_date_parse`` call the alerts API uses) or ``until`` (an absolute time from
    Slack's datetimepicker, which must be in the future and at most ``SLACK_SNOOZE_MAX_DAYS``
    out).

    Owns all alert-side authorization and the mutation itself. `user` must already be confirmed
    as a member of the alert's Slack-connected organization by the caller — the alert_id and
    duration come from an untrusted Slack button value (user-editable hog function config), so
    every access decision here is re-derived from the alert row, never taken on trust from the
    caller.
    """
    if (duration is None) == (until is None):
        raise ValueError("Pass exactly one of duration or until")
    try:
        # Slack webhook: no team context, and alert_id/duration come from an untrusted Slack
        # button value. Authorization is derived below from the alert row itself (project
        # membership + insight viewer access), never taken on trust from the caller.
        # nosemgrep: idor-lookup-without-team, idor-taint-user-input-to-model-get
        alert = AlertConfiguration.objects.select_related("insight", "team").get(id=alert_id)
    except AlertConfiguration.DoesNotExist:
        return _snooze_native_from_slack(alert_id, user=user, duration=duration, until=until)

    if not _can_snooze_from_slack(alert, user=user):
        return "no_access"

    if not _is_enabled(alert):
        # Fast path only — not the authoritative check. A concurrent disable between here and
        # the row-locked re-check below must still be caught, so this just avoids taking a lock
        # for the common case.
        return "disabled"

    snoozed_until = _slack_snoozed_until(duration=duration, until=until)
    if snoozed_until is None:
        return "invalid_until"

    with transaction.atomic():
        try:
            # Authoritative re-check under a row lock: without this, a concurrent disable
            # between the fast-path check above and this mutation would still persist
            # enabled=False alongside state=SNOOZED — a state the alert should never be in.
            # nosemgrep: idor-lookup-without-team, idor-taint-user-input-to-model-get
            locked_alert = AlertConfiguration.objects.select_for_update().get(id=alert_id)
        except AlertConfiguration.DoesNotExist:
            return "not_found"

        if locked_alert.platform_owned:
            return _snooze_moved_from_slack(locked_alert, user=user, snoozed_until=snoozed_until)
        if not _is_enabled(locked_alert):
            return "disabled"

        with ActingUserContext(user):
            state_fields = apply_snooze(locked_alert)
            locked_alert.snoozed_until = snoozed_until
            locked_alert.save(update_fields=[*state_fields, "snoozed_until"])
            AlertCheck.objects.create(
                alert_configuration=locked_alert,
                calculated_value=None,
                condition=locked_alert.condition,
                targets_notified={},
                state=locked_alert.state,
                error=None,
            )

    return "snoozed"


def _snooze_moved_from_slack(alert: AlertConfiguration, *, user: User, snoozed_until: datetime) -> SlackSnoozeOutcome:
    """Snoozes an alert the platform owns, whose row the caller locked, on its copy alone, which holds
    whether it is on and mutes its delivery."""
    # Deferred: platform_ownership reaches this module back.
    from products.alerts.backend.activity_logging import log_platform_alert_edit  # noqa: PLC0415
    from products.alerts.backend.platform_ownership import on_updated, show_locked_copy  # noqa: PLC0415

    if not show_locked_copy(alert):
        return "not_found"
    if not alert.enabled:
        return "disabled"
    before = shallow_copy(alert)
    alert.snoozed_until = snoozed_until
    with ActingUserContext(user):
        try:
            on_updated(alert, snooze_changed=True)
        except (contracts.PlatformCannotOwn, InvalidPlatformAlertEdit) as error:
            capture_exception(error, {"alert_id": str(alert.id)})
            transaction.set_rollback(True)
            return "not_snoozable"
    log_platform_alert_edit(before, alert, user=user, was_impersonated=False)
    return "snoozed"


def _is_enabled(alert: AlertConfiguration) -> bool:
    """Whether the alert is on. The copy of an alert the platform owns holds whether it is on."""
    if not alert.platform_owned:
        return alert.enabled
    copy = owned_copies_by_legacy_id(
        team_id=alert.team_id, source_kind=SourceKind.INSIGHT, legacy_configuration_ids=[alert.id]
    ).get(alert.id)
    return copy is not None and copy.enabled


def _can_snooze_from_slack(alert: AlertConfiguration, *, user: User) -> bool:
    # Mirrors TeamMemberAccessPermission (posthog/permissions.py): a non-admin member with no
    # explicit membership in a private project must be denied, even though they belong to the
    # organization. effective_membership_level falls back to the plain org membership level when
    # the organization doesn't have ACCESS_CONTROL, so this never false-denies on non-EE orgs.
    if UserPermissions(user).team(alert.team).effective_membership_level is None:
        logger.warning("alert_snooze_no_project_membership", alert_id=str(alert.id), user_id=user.id)
        return False

    # Project membership doesn't imply access to every insight in it — mirrors
    # _require_insight_viewer_access, the same check the alerts API itself uses.
    if not UserAccessControl(user, team=alert.team).check_access_level_for_object(alert.insight, "viewer"):
        logger.warning("alert_snooze_no_insight_access", alert_id=str(alert.id), user_id=user.id)
        return False
    return True


def _slack_snoozed_until(*, duration: str | None, until: datetime | None) -> datetime | None:
    """When a Slack snooze ends, in UTC, or None for an `until` outside the allowed window."""
    if duration is not None:
        # always store snoozed_until as UTC time, as we look at current UTC time to check when to
        # run alerts — same call the alerts API uses so "1d" means the same thing everywhere.
        return relative_date_parse(duration, ZoneInfo("UTC"), increase=True, always_truncate=True)
    assert until is not None
    now = timezone.now()
    if until <= now or until > now + timedelta(days=SLACK_SNOOZE_MAX_DAYS):
        return None
    return until.astimezone(ZoneInfo("UTC"))


def _snooze_native_from_slack(
    alert_id: uuid.UUID, *, user: User, duration: str | None, until: datetime | None
) -> SlackSnoozeOutcome:
    """`snooze_alert_from_slack` for an insight alert with no insight row, whose snooze the platform keeps."""
    team_id = configuration_team_id(public_id=alert_id, source_kind=SourceKind.INSIGHT)
    if team_id is None:
        return "not_found"
    try:
        alert = _native_alert(team_id=team_id, alert_id=alert_id)
    except AlertConfiguration.DoesNotExist:
        return "not_found"
    if not _can_snooze_from_slack(alert, user=user):
        return "no_access"
    if not alert.enabled:
        return "disabled"
    snoozed_until = _slack_snoozed_until(duration=duration, until=until)
    if snoozed_until is None:
        return "invalid_until"
    with transaction.atomic(), ActingUserContext(user):
        # Rechecked under the platform's lock, so a concurrent disable never ends up snoozed.
        view = rowless_insight_alert_view(team_id, alert_id, lock=True)
        if view is None:
            return "not_found"
        if not view.enabled:
            return "disabled"
        try:
            snoozed = update_configuration(
                team_id=team_id,
                source_kinds=[SourceKind.INSIGHT.value],
                configuration_id=view.id,
                change=lambda stored: stored,
                snooze_until=snoozed_until,
                snooze_changed=True,
                # A snooze changes no setting the guard checks.
                source_checked=True,
            )
        except InvalidPlatformAlertEdit as error:
            capture_exception(error, {"alert_id": str(alert_id)})
            return "not_snoozable"
        if snoozed is not None and view.legacy_configuration_id is not None:
            # Deferred: activity logging reaches this module back.
            from products.alerts.backend.activity_logging import log_platform_alert_edit  # noqa: PLC0415

            # A copy whose row is gone keeps its history where its row's edits wrote it.
            after = shallow_copy(alert)
            after.snoozed_until = snoozed_until
            log_platform_alert_edit(alert, after, user=user, was_impersonated=False)
    return "snoozed" if snoozed is not None else "not_found"


FIRING_ALERT_CANDIDATES = 200


def list_firing_alerts_created_by(
    team: Team, user: User, *, include_metrics_insights: bool, limit: int
) -> list[contracts.FiringAlert]:
    """Firing alerts the user created on insights they can view, newest first, with or without an insight row."""
    now = timezone.now()
    alerts = (
        _insight_owned_rows()
        .filter(
            team_id=team.id,
            enabled=True,
            state=AlertState.FIRING,
            created_by_id=user.id,
            insight__deleted=False,
        )
        .filter(Q(snoozed_until__isnull=True) | Q(snoozed_until__lt=now))
    )
    if not include_metrics_insights:
        alerts = alerts.exclude(id__in=alerts.filter(METRICS_INSIGHT_QUERY_FILTER).values("id"))
    access = UserAccessControl(user, team=team)
    rows = alerts.select_related("insight").order_by("-created_at")[:FIRING_ALERT_CANDIDATES]
    native = (
        (configuration, insight)
        for configuration, insight in _platform_enabled_alerts(
            team_id=team.id, limit=FIRING_ALERT_CANDIDATES, created_by_id=user.id, firing_at=now
        )
        if include_metrics_insights or not _is_metrics_insight(insight)
    )
    viewable = _newest_viewable(rows, native, access=access, candidates=FIRING_ALERT_CANDIDATES)
    return [
        contracts.FiringAlert(
            id=candidate.id,
            name=candidate.name,
            insight_name=candidate.insight.name or candidate.insight.derived_name,
            insight_short_id=candidate.insight.short_id,
        )
        for candidate in islice(viewable, limit)
    ]


def _is_metrics_insight(insight: Insight) -> bool:
    """`METRICS_INSIGHT_QUERY_FILTER`, for an insight already loaded."""
    query = insight.query if isinstance(insight.query, dict) else {}
    source = query.get("source")
    return "MetricsQuery" in (query.get("kind"), source.get("kind") if isinstance(source, dict) else None)


ENABLED_ALERT_CANDIDATES = 500


def list_enabled_alerts(team: Team, user: User, *, limit: int) -> list[contracts.EnabledAlert]:
    """Enabled alerts on insights the user can view, newest first, with or without an insight row."""
    access = UserAccessControl(user, team=team)
    rows = (
        _insight_owned_rows()
        .filter(team_id=team.id, enabled=True, insight__deleted=False)
        .select_related("insight")
        .order_by("-created_at")[:ENABLED_ALERT_CANDIDATES]
    )
    native = _platform_enabled_alerts(team_id=team.id, limit=ENABLED_ALERT_CANDIDATES)
    viewable = _newest_viewable(rows, native, access=access, candidates=ENABLED_ALERT_CANDIDATES)
    return [
        contracts.EnabledAlert(
            id=candidate.id,
            name=candidate.name,
            insight_name=candidate.insight.name or candidate.insight.derived_name,
            insight_short_id=candidate.insight.short_id,
        )
        for candidate in islice(viewable, limit)
    ]


ERRORED_ALERT_PAGE_GROWTH = 4


def list_errored_alerts(team: Team, access: UserAccessControl, *, limit: int) -> list[contracts.ErroredAlert]:
    """Enabled alerts whose checks fail, on insights the reader can view, newest first, with or without
    an insight row. Reads a page of candidates, and a larger one only while too few are viewable."""
    now = timezone.now()
    errored_rows = (
        _insight_owned_rows()
        .filter(team_id=team.id, enabled=True, state=AlertState.ERRORED, insight__deleted=False)
        .select_related("insight")
        .order_by("-created_at")
    )
    candidates = limit * ERRORED_ALERT_PAGE_GROWTH
    while True:
        rows = list(errored_rows[:candidates])
        owned = _platform_enabled_alerts(team_id=team.id, limit=candidates, errored_at=now)
        viewable = list(islice(_newest_viewable(rows, owned, access=access, candidates=candidates), limit))
        if len(viewable) >= limit or (len(rows) < candidates and len(owned) < candidates):
            break
        candidates *= ERRORED_ALERT_PAGE_GROWTH
    return [
        contracts.ErroredAlert(
            id=candidate.id,
            name=candidate.name,
            insight_name=candidate.insight.name or candidate.insight.derived_name,
            insight_short_id=candidate.insight.short_id,
            last_checked_at=candidate.last_checked_at,
        )
        for candidate in viewable
    ]


@frozen
class _EnabledCandidate:
    created_at: datetime
    id: uuid.UUID
    name: str
    insight: Insight
    last_checked_at: datetime | None = None


def _newest_viewable(
    rows: Iterable[AlertConfiguration],
    native: Iterable[tuple[EnabledNativeConfiguration, Insight]],
    *,
    access: UserAccessControl,
    candidates: int,
) -> Iterator[_EnabledCandidate]:
    """Alerts with and without an insight row, newest first, cut to `candidates` before the access
    check, then those on insights the user can view."""
    merged = sorted(
        [
            *(
                _EnabledCandidate(
                    created_at=alert.created_at,
                    id=alert.id,
                    name=alert.name,
                    insight=alert.insight,
                    last_checked_at=alert.last_checked_at,
                )
                for alert in rows
            ),
            *(
                _EnabledCandidate(
                    created_at=configuration.created_at,
                    id=configuration.public_id,
                    name=configuration.name,
                    insight=insight,
                )
                for configuration, insight in native
            ),
        ],
        key=lambda candidate: candidate.created_at,
        reverse=True,
    )[:candidates]
    return (candidate for candidate in merged if access.check_access_level_for_object(candidate.insight, "viewer"))


def _platform_enabled_alerts(
    *,
    team_id: int,
    limit: int,
    created_by_id: int | None = None,
    subscribed_by_id: int | None = None,
    firing_at: datetime | None = None,
    errored_at: datetime | None = None,
) -> list[tuple[EnabledNativeConfiguration, Insight]]:
    """The team's newest `limit` enabled insight alerts the platform owns, with or without an insight
    row, newest first, each with its insight. With `subscribed_by_id`, only the ones that user subscribes
    to. With `firing_at`, only the ones firing then, and with
    `errored_at` only the ones errored then. An alert whose insight is gone or deleted is left out, as a
    row's is."""
    configurations = enabled_native_configurations(
        team_ids=[team_id],
        source_kind=SourceKind.INSIGHT,
        created_by_id=created_by_id,
        subscribed_by_id=subscribed_by_id,
        limit=limit,
        firing_at=firing_at,
        errored_at=errored_at,
        owned_copies=True,
    )
    insight_ids = {
        insight_id
        for configuration in configurations
        if isinstance(insight_id := configuration.source_config.get("insight_id"), int)
    }
    insights = {
        insight.id: insight
        for insight in insights_including_soft_deleted_for_team(team_id=team_id, insight_ids=insight_ids)
        if not insight.deleted
    }
    return [
        (configuration, insights[insight_id])
        for configuration in configurations
        if (insight_id := configuration.source_config.get("insight_id")) in insights
    ]


WATCHED_ROWS_PER_INSIGHT = 4


def insight_short_ids_watched_by(*, team_id: int, user_id: int, limit: int) -> list[str]:
    """Short ids of insights with an enabled alert that the user created or subscribes to, newest alert first."""
    candidates = limit * WATCHED_ROWS_PER_INSIGHT
    # An alert the insight stack owns may have no platform copy, so its subscriptions name who follows it.
    follows = AlertSubscription.objects.filter(alert_configuration=OuterRef("pk"), user_id=user_id, subscribed=True)
    rows = list(
        _insight_owned_rows()
        .filter(team_id=team_id, insight__deleted=False, enabled=True)
        .filter(Q(created_by_id=user_id) | Q(Exists(follows)))
        .order_by("-created_at")
        .values_list("created_at", "insight__short_id")[:candidates]
    )
    created = _platform_enabled_alerts(team_id=team_id, created_by_id=user_id, limit=candidates)
    subscribed = _platform_enabled_alerts(team_id=team_id, subscribed_by_id=user_id, limit=candidates)
    platform = [(configuration.created_at, insight.short_id) for configuration, insight in [*created, *subscribed]]
    newest_first = sorted([*rows, *platform], key=lambda row: row[0], reverse=True)
    return list(dict.fromkeys(short_id for _, short_id in newest_first))[:limit]


def validate_alert_write(
    attrs: dict[str, Any],
    *,
    instance: contracts.AlertValidationState | None,
    query: dict[str, Any] | None,
    insight_kind: NodeKind | None,
    team: Team,
    actor: User,
    owner: User | None,
) -> dict[str, Any]:
    from products.alerts.backend.logic.alert_validation import validate_alert_write as validate

    return validate(
        attrs,
        instance=instance,
        query=query,
        insight_kind=insight_kind,
        team=team,
        organization=team.organization,
        actor=actor,
        owner=owner,
    )


def take_alert_ownership(
    *,
    team_id: int,
    alert_id: uuid.UUID,
    actor: User,
    owner: User,
    was_impersonated: bool,
    analytics_props: AnalyticsProps | None = None,
    has_metrics_scope: bool = True,
) -> None:
    from products.alerts.backend.logic.ownership import (
        take_alert_ownership as transfer,  # noqa: PLC0415 -- platform write helpers depend on this facade
    )

    transfer(
        team_id=team_id,
        alert_id=alert_id,
        actor=actor,
        owner=owner,
        was_impersonated=was_impersonated,
        analytics_props=analytics_props,
        has_metrics_scope=has_metrics_scope,
    )


def _native_alert(*, team_id: int, alert_id: uuid.UUID) -> AlertConfiguration:
    """The insight alert with no insight row under the public id `alert_id`, as the API presents it.
    Raises `AlertConfiguration.DoesNotExist`, as a missing row does."""
    view = rowless_insight_alert_view(team_id, alert_id)
    alert = AlertConfiguration.from_platform_view(view, team_id=team_id) if view is not None else None
    if alert is None:
        raise AlertConfiguration.DoesNotExist(f"No insight alert {alert_id} in team {team_id}")
    return alert


def teams_with_row_linked_investigations() -> list[int]:
    """The teams with an insight alert investigation that still links a legacy row."""
    return investigation_row_detach.teams_with_row_linked_investigations()


def detach_investigations_from_rows(team_id: int, *, batch_size: int, apply: bool) -> int:
    """Clears the legacy row link on the team's investigations of alerts the platform owns, in batches,
    and returns how many it cleared, or would clear without `apply`."""
    return investigation_row_detach.detach_investigations_from_rows(team_id, batch_size=batch_size, apply=apply)


__all__ = [
    "DETECTOR_PAUSED_ERROR_CODES",
    "DETECTOR_UNAVAILABLE_ERROR_CODES",
    "FORECAST_DETECTOR_PAUSED_ERROR_CODE",
    "FORECAST_DETECTOR_REJECTED_ERROR_CODE",
    "FORECAST_DETECTOR_UNAVAILABLE_ERROR_CODE",
    "FORECAST_DETECTOR_UNAVAILABLE_MESSAGE",
    "LLM_DETECTOR_PAUSED_ERROR_CODE",
    "LLM_DETECTOR_UNAVAILABLE_ERROR_CODE",
    "LLM_DETECTOR_UNAVAILABLE_MESSAGE",
    "LLM_EVALUATE_EXECUTOR",
    "MAX_CONCURRENT_MODEL_CALLS",
    "MAX_PROMPT_POINTS",
    "ForecastDetectorPausedError",
    "ForecastDetectorUnavailableError",
    "LLMAlertRefusal",
    "LLMAlertWrite",
    "LLMDetectorError",
    "LLMDetectorMisconfiguredError",
    "LLMDetectorPausedError",
    "LLMDetectorUnavailableError",
    "UNAVAILABLE_ERRORS_BY_NAME",
    "admit_llm_alert_write",
    "take_alert_ownership",
    "calls_ai_gateway",
    "forecast_detector_access_error",
    "forecast_rule",
    "is_llm_detector_config",
    "key_scopes_lack_metrics",
    "llm_detector_access_error",
    "validate_alert_write",
]
