"""The insight alert a platform alert stands for: its insight row for a copy, or one built from the
platform alert's settings when insight keeps no row for it."""

from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import Any, Final
from uuid import UUID

from django.db.models import Prefetch, prefetch_related_objects

from posthog.models.tagged_item import TaggedItem
from posthog.models.team import Team
from posthog.models.user import User
from posthog.schema_enums import AlertCalculationInterval, InsightThresholdType

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.alerts.backend.facade.contracts import MovedAlertSettings
from products.alerts.backend.models.alert import AlertConfiguration, Threshold
from products.alerts_platform.backend.facade.api import (
    delete_owned_configuration,
    get_configuration,
    held_configuration,
    list_configurations,
    native_configuration_ids_by_source_config,
    native_configuration_matches,
    owned_copies_by_legacy_id,
    update_configuration,
)
from products.alerts_platform.backend.facade.contracts import (
    SOURCE_CONDITION_KEY,
    ActivitySource,
    Grouping,
    GroupingMode,
    NativeConfigurationMatch,
    PlatformAlertCheckInput,
    PlatformAlertConfigurationView,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import (
    PlatformAlertConfigurationRecurrenceUnit as RecurrenceUnit,
    PlatformAlertOwner,
)
from products.alerts_platform.backend.facade.scheduling import REAL_TIME_CADENCE_MINUTES
from products.product_analytics.backend.facade.api import insights_including_soft_deleted_for_team
from products.product_analytics.backend.facade.models import Insight

# The one label a grouped insight alert splits on: each breakdown value is a group.
BREAKDOWN_GROUPING_KEY: Final = "breakdown"
BREAKDOWN_GROUPING: Final = Grouping(mode=GroupingMode.BY_RESULT_LABELS, keys=(BREAKDOWN_GROUPING_KEY,))


def fires_per_breakdown_value(grouping: Grouping) -> bool:
    return grouping.splits_like(BREAKDOWN_GROUPING)


def insight_grouping(stored: Grouping, *, per_breakdown_value: bool | None) -> Grouping:
    """The grouping an edit leaves on an insight alert. None keeps the stored one, and so does a
    setting it already has, so the stored instance cap survives."""
    if per_breakdown_value is None or per_breakdown_value == fires_per_breakdown_value(stored):
        return stored
    return BREAKDOWN_GROUPING if per_breakdown_value else Grouping()


# Minutes for the real-time, 15-minute and hourly cadences, a calendar unit for the rest. A calendar
# unit reads its cadence from the unit, so its minutes only feed the shard offset, which an anchored
# unit ignores.
RECURRENCE: Final[dict[str, tuple[int, str | None]]] = {
    AlertCalculationInterval.REAL_TIME: (REAL_TIME_CADENCE_MINUTES, None),
    AlertCalculationInterval.EVERY_15_MINUTES: (15, None),
    AlertCalculationInterval.HOURLY: (60, None),
    AlertCalculationInterval.DAILY: (60 * 24, RecurrenceUnit.DAY),
    AlertCalculationInterval.WEEKLY: (60 * 24 * 7, RecurrenceUnit.WEEK),
    AlertCalculationInterval.MONTHLY: (60 * 24 * 30, RecurrenceUnit.MONTH),
}


# Settings only the insight API may change, because it checks them against the insight's query or
# against its project's model spend. An edit through the platform API keeps their stored values.
INSIGHT_ROW_SETTINGS: Final = frozenset(
    {
        "config",
        "skip_weekend",
        "evaluation_delay_intervals",
        "investigation_agent_enabled",
        "investigation_gates_notifications",
        "investigation_inconclusive_action",
    }
)


def insight_row_settings(alert: AlertConfiguration) -> dict[str, Any]:
    """The `INSIGHT_ROW_SETTINGS` of an insight row, as its platform copy stores them."""
    return {
        "config": alert.config,
        "skip_weekend": bool(alert.skip_weekend),
        "evaluation_delay_intervals": alert.evaluation_delay_intervals,
        "investigation_agent_enabled": alert.investigation_agent_enabled,
        "investigation_gates_notifications": alert.investigation_gates_notifications,
        "investigation_inconclusive_action": alert.investigation_inconclusive_action,
    }


def interval_of(check_interval_minutes: int) -> str | None:
    """The insight cadence a platform alert's `check_interval_minutes` stands for, or None for one insight has not."""
    return next((interval for interval, (minutes, _) in RECURRENCE.items() if minutes == check_interval_minutes), None)


def insight_of(team_id: int, source_config: dict) -> Insight | None:
    """The insight a platform alert reads, or None when it is gone or deleted."""
    insight_id = source_config.get("insight_id")
    if not isinstance(insight_id, int):
        return None
    found = insights_including_soft_deleted_for_team(team_id=team_id, insight_ids=[insight_id])
    return found[0] if found and not found[0].deleted else None


def insight_activity_source(team_id: int, source_config: Mapping[str, Any]) -> ActivitySource | None:
    """The insight an insight alert watches, named on the alert's activity log entries. None once the
    insight is gone."""
    insight = insight_of(team_id, dict(source_config))
    if insight is None:
        return None
    return ActivitySource(id=insight.short_id, name=insight.name or insight.derived_name or insight.short_id)


def subscribers_with_insight_access(*, team_id: int, configuration_id: UUID, user_ids: Collection[int]) -> list[int]:
    """The users who can still view the insight an insight alert watches, named by its platform id or its
    public id. Nobody, once it is gone."""
    configuration = get_configuration(
        team_id=team_id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=configuration_id
    ) or rowless_insight_alert_view(team_id, configuration_id)
    insight = insight_of(team_id, configuration.source_config) if configuration is not None else None
    if insight is None:
        return []
    controls = UserAccessControl.for_user_ids(user_ids=user_ids, team=Team.objects.get(id=team_id))
    return [
        user_id for user_id, control in controls.items() if control.check_access_level_for_object(insight, "viewer")
    ]


def evaluation_alert(check: PlatformAlertCheckInput) -> AlertConfiguration | None:
    """The alert a check evaluates: a copy's insight row, or, for an alert insight keeps no row for,
    one built from the platform alert. A copy whose row is gone is built under its row's id, as
    `checked_alert` builds it. None when its insight is gone."""
    if check.legacy_configuration_id is None:
        return alert_from_platform(check, team_id=check.team_id, enabled=True)
    return legacy_alert(team_id=check.team_id, alert_id=check.legacy_configuration_id) or checked_alert(check)


def checked_alert(check: PlatformAlertCheckInput) -> AlertConfiguration | None:
    """The alert a scheduled check evaluates, built from the platform alert alone, whether or not insight
    keeps a row for it. None when its insight is gone.

    A copy's alert takes its row's id, because the copy's HogFunctions, its chart and its earlier AI
    checks are keyed by that id. Its owner and handover time come from the copy, because the AI
    detector reads the checks from before the handover from the row's history and the later ones
    from the platform's.
    """
    alert = alert_from_platform(check, team_id=check.team_id, enabled=True)
    if alert is None:
        return None
    alert.owner = PlatformAlertOwner.PLATFORM if check.owned_by_platform else PlatformAlertOwner.SOURCE
    alert.owner_changed_at = check.owner_changed_at
    return alert


def investigated_alert(team_id: int, alert_id: UUID) -> AlertConfiguration | None:
    """The alert an investigation names, by its public id or its platform alert's id: its insight row,
    or one built from the platform alert under its public id when insight keeps no row for it. None
    when both are gone."""
    if (alert := legacy_alert(team_id=team_id, alert_id=alert_id)) is not None:
        return alert
    configuration = get_configuration(
        team_id=team_id, source_kinds=[SourceKind.INSIGHT.value], configuration_id=alert_id
    )
    if configuration is not None and configuration.legacy_configuration_id is not None:
        # A copy named by its own id, as an investigation keeps it: its row while it has one.
        if (alert := legacy_alert(team_id=team_id, alert_id=configuration.legacy_configuration_id)) is not None:
            return alert
        if configuration.owner != PlatformAlertOwner.PLATFORM:
            return None
    if configuration is None:
        configuration = rowless_insight_alert_view(team_id, alert_id)
    if configuration is None:
        return None
    return alert_from_platform(configuration, team_id=team_id, enabled=configuration.enabled)


def charted_alert(team_id: int, alert_id: UUID) -> tuple[AlertConfiguration, UUID | None] | None:
    """The alert a firing's chart is drawn for, and the id the platform keeps its destinations under.

    An alert the platform owns is built from the platform alert, so its creator, threshold and
    insight come from there and not from its insight row. A copy keeps its row's id, which its
    HogFunctions and its line on the chart are keyed by. The row is read only for an alert the
    insight stack still owns, which has no platform destinations. None when the alert is gone."""
    copy = owned_copies_by_legacy_id(
        team_id=team_id, source_kind=SourceKind.INSIGHT, legacy_configuration_ids=[alert_id]
    ).get(alert_id)
    if copy is None:
        alert = investigated_alert(team_id, alert_id)
        if alert is None:
            return None
        return alert, alert.id if alert._state.adding else None
    alert = alert_from_platform(copy, team_id=team_id, enabled=copy.enabled)
    if alert is None:
        return None
    return alert, copy.id


def rowless_insight_alert_view(
    team_id: int, alert_id: UUID, *, lock: bool = False
) -> PlatformAlertConfigurationView | None:
    """The team's insight alert the platform keeps under the public id `alert_id`, for a caller that
    found no insight row under it: one created with no insight row, or a copy the platform owns whose
    row is gone. None otherwise. With `lock`, its row stays locked until the caller's transaction ends."""
    return held_configuration(team_id=team_id, source_kinds=[SourceKind.INSIGHT.value], public_id=alert_id, lock=lock)


def enable_native_insight_alert(*, team_id: int, alert_id: UUID) -> PlatformAlertConfigurationView | None:
    """Turns on an insight alert with no insight row, named by its platform id, through the platform's
    admission, once the insight API has run its own checks. None when it is gone.

    Raises `InvalidPlatformAlertEdit` when the admission refuses it.
    """
    return update_configuration(
        team_id=team_id,
        source_kinds=[SourceKind.INSIGHT.value],
        configuration_id=alert_id,
        change=lambda stored: replace(stored, enabled=True),
        source_checked=True,
    )


def delete_native_insight_alert(*, team_id: int, alert_id: UUID) -> None:
    """Deletes an insight alert with no insight row, named by its public id: sends the resolves of its
    open firings while its destinations still exist, then removes them and the alert. Call it outside
    any transaction."""
    view = rowless_insight_alert_view(team_id, alert_id)
    if view is not None:
        delete_owned_configuration(team_id=team_id, configuration_id=view.id)


def native_insight_alert_matches(
    team_id: int,
    *,
    search: str | None,
    owned_copies: bool = False,
    insight_id: int | None = None,
    created_by_id: int | None = None,
) -> tuple[NativeConfigurationMatch, ...]:
    """Every insight alert with no insight row, and with `owned_copies` the copies the platform owns,
    or with `search` the ones whose name matches it. With `insight_id` or `created_by_id`, only the
    ones on that insight or by that creator."""
    return native_configuration_matches(
        team_id=team_id,
        source_kind=SourceKind.INSIGHT,
        search=search,
        owned_copies=owned_copies,
        source_config_contains={"insight_id": insight_id} if insight_id is not None else None,
        created_by_id=created_by_id,
    )


def native_insight_alert_views(
    team_id: int, alert_ids: Collection[UUID], *, owned_copies: bool = False
) -> tuple[PlatformAlertConfigurationView, ...]:
    """The insight alerts with no insight row under these platform ids, as the platform keeps them, in no
    particular order. With `owned_copies`, also the copies the platform owns under them, whatever their
    rows."""
    if not alert_ids:
        return ()
    page = list_configurations(
        team_id=team_id,
        source_kinds=[SourceKind.INSIGHT.value],
        limit=len(alert_ids),
        offset=0,
        configuration_ids=alert_ids,
        held_only=True,
    )
    return tuple(
        configuration
        for configuration in page.configurations
        if owned_copies or configuration.legacy_configuration_id is None
    )


def native_insight_alert_ids_by_insight(
    team_id: int, insight_ids: Collection[int], *, row_ids: Collection[UUID] | None = None
) -> dict[int, list[UUID]]:
    """The platform ids of the team's insight alerts with no insight row on these insights, oldest first.
    With `row_ids`, the insight rows the caller holds, also the copies the platform owns of any other row,
    which a copy whose row was deleted is. An insight with none is left out."""
    return native_configuration_ids_by_source_config(
        team_id=team_id,
        source_kind=SourceKind.INSIGHT,
        source_config_key="insight_id",
        values=insight_ids,
        owned_copies_except=row_ids,
    )


def presented_alert(configuration: PlatformAlertConfigurationView, *, team_id: int) -> AlertConfiguration | None:
    """An unsaved alert that presents an insight alert with no insight row the way the API shows a
    row. Its `save` and `delete` raise, because every write goes to the platform. None when its
    insight is gone."""
    alert = alert_from_platform(configuration, team_id=team_id, enabled=configuration.enabled)
    return _presented(alert, configuration) if alert is not None else None


def presented_alerts(
    configurations: Collection[PlatformAlertConfigurationView], *, team_id: int
) -> dict[UUID, AlertConfiguration]:
    """`presented_alert` for a page of alerts, keyed by id, loading their insights and creators in
    one query each. An alert whose insight is gone is left out."""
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
    prefetch_related_objects(
        list(insights.values()),
        "team__organization",
        # Where the alert serializer reads an insight's tags, as the viewset prefetches them for rows.
        Prefetch("tagged_items", queryset=TaggedItem.objects.select_related("tag"), to_attr="prefetched_tags"),
    )
    creator_ids = {configuration.created_by_id for configuration in configurations} - {None}
    creators = {user.id: user for user in User.objects.filter(id__in=creator_ids)}
    presented: dict[UUID, AlertConfiguration] = {}
    for configuration in configurations:
        insight_id = configuration.source_config.get("insight_id")
        insight = insights.get(insight_id) if isinstance(insight_id, int) else None
        if insight is None:
            continue
        alert = _built_alert(
            configuration,
            insight=insight,
            created_by=creators.get(configuration.created_by_id) if configuration.created_by_id is not None else None,
            enabled=configuration.enabled,
        )
        presented[configuration.id] = _presented(alert, configuration)
    return presented


def _presented(alert: AlertConfiguration, configuration: PlatformAlertConfigurationView) -> AlertConfiguration:
    alert.created_at = configuration.created_at
    # The platform checked the alert from its creation, so its whole history is the platform's.
    alert.owner_changed_at = configuration.created_at
    # The schedule's minute, which a row keeps as its start time and the platform as its anchor.
    alert.schedule_start_time = configuration.anchor_time
    if alert.threshold is None:
        # Every insight row has a threshold, and the API's readers expect one.
        alert.threshold = Threshold(
            team=alert.team, insight=alert.insight, configuration={"type": InsightThresholdType.ABSOLUTE.value}
        )
    # An unsaved threshold has no `created_at`, which the API's readers expect, and a fresh id on
    # every read. The alert's id keeps the threshold's id the same from one read to the next.
    alert.threshold.created_at = configuration.created_at
    alert.threshold.id = configuration.destination_alert_id
    # What the viewset annotates on a row. The platform's last check replaces it when there is one.
    alert.last_value = None  # type: ignore[attr-defined]
    # An alert with no insight row has no subscriptions. Cached as the viewset prefetches them for
    # rows, so the serializer does not query for each alert.
    alert._prefetched_objects_cache = {"subscribed_users": User.objects.none()}  # type: ignore[attr-defined]
    for method in ("save", "delete"):
        setattr(alert, method, _no_insight_row)
    return alert


def _no_insight_row(*args: object, **kwargs: object) -> None:
    raise TypeError("This insight alert has no insight row. Write it through the platform.")


def alert_from_platform(
    configuration: PlatformAlertCheckInput | PlatformAlertConfigurationView, *, team_id: int, enabled: bool
) -> AlertConfiguration | None:
    """An unsaved insight alert with the platform alert's settings, so the insight evaluation and
    its investigations run it unchanged. None when its insight is gone."""
    insight = insight_of(team_id, configuration.source_config)
    if insight is None:
        return None
    # Prefetched for the same reason as `legacy_alert`'s.
    prefetch_related_objects([insight], "team__organization", "tagged_items__tag")
    created_by_id = configuration.created_by_id
    created_by = User.objects.filter(id=created_by_id).first() if created_by_id is not None else None
    return _built_alert(configuration, insight=insight, created_by=created_by, enabled=enabled)


def _built_alert(
    configuration: PlatformAlertCheckInput | PlatformAlertConfigurationView,
    *,
    insight: Insight,
    created_by: User | None,
    enabled: bool,
) -> AlertConfiguration:
    threshold_config = _threshold_of(configuration)
    alert = AlertConfiguration(
        id=configuration.destination_alert_id,
        team=insight.team,
        insight=insight,
        enabled=enabled,
        threshold=Threshold(
            team=insight.team,
            insight=insight,
            name=_threshold_name_of(configuration) or "",
            configuration=threshold_config,
        )
        if threshold_config
        else None,
        owner=PlatformAlertOwner.PLATFORM,
        created_by=created_by,
        **_row_settings(configuration),
    )
    alert.fires_per_breakdown_value = fires_per_breakdown_value(configuration.grouping)
    return alert


def _threshold_of(configuration: PlatformAlertCheckInput | PlatformAlertConfigurationView) -> dict[str, Any] | None:
    return (configuration.source_config.get(SOURCE_CONDITION_KEY) or {}).get("threshold")


def _threshold_name_of(configuration: PlatformAlertCheckInput | PlatformAlertConfigurationView) -> str | None:
    """None for a copy made before copies held the name, whose row's threshold keeps it."""
    return (configuration.source_config.get(SOURCE_CONDITION_KEY) or {}).get("threshold_name")


def _row_settings(configuration: PlatformAlertCheckInput | PlatformAlertConfigurationView) -> dict[str, Any]:
    """A platform alert's settings, by the insight row field that holds each one, apart from `enabled`,
    the threshold and the insight."""
    source_config = configuration.source_config
    condition = source_config.get(SOURCE_CONDITION_KEY) or {}
    return {
        "name": configuration.name,
        "config": source_config.get("config") or {},
        "condition": condition.get("comparison") or {},
        "detector_config": condition.get("detector"),
        "calculation_interval": interval_of(configuration.check_interval_minutes),
        "skip_weekend": source_config.get("skip_weekend", False),
        "evaluation_delay_intervals": source_config.get("evaluation_delay_intervals", 0),
        "investigation_agent_enabled": source_config.get("investigation_agent_enabled", False),
        "investigation_gates_notifications": source_config.get("investigation_gates_notifications", False),
        "investigation_inconclusive_action": source_config.get("investigation_inconclusive_action", "notify"),
        "schedule_restriction": configuration.schedule_restriction,
        "snoozed_until": configuration.snooze_until,
    }


def moved_alert_settings(*, team_id: int, alert_ids: Collection[UUID]) -> dict[UUID, MovedAlertSettings]:
    """The settings the platform copy of each named alert holds, for the alerts the platform owns. The
    insight is left out, because the API checks the reader's access to the row's insight."""
    views = owned_copies_by_legacy_id(
        team_id=team_id, source_kind=SourceKind.INSIGHT, legacy_configuration_ids=alert_ids
    )
    return {
        alert_id: MovedAlertSettings(
            fields={**_copied_row_settings(view), "enabled": view.enabled},
            threshold=_threshold_of(view),
            threshold_name=_threshold_name_of(view),
            schedule_start_time=view.anchor_time,
            created_by_id=view.created_by_id,
            fires_per_breakdown_value=fires_per_breakdown_value(view.grouping),
        )
        for alert_id, view in views.items()
    }


def show_copy_settings(alerts: Collection[AlertConfiguration]) -> set[UUID]:
    """Puts the settings each moved alert's copy holds on its insight row, in place, and returns the ids
    of the alerts that have a copy. The row stops changing once the platform owns the alert, so its own
    values may be stale. An alert saved afterwards would write the copy's settings to its row."""
    rows = {alert.id: alert for alert in alerts if alert.platform_owned and not alert.has_no_insight_row}
    if not rows:
        return set()
    team_id = next(iter(rows.values())).team_id
    settings_by_id = moved_alert_settings(team_id=team_id, alert_ids=list(rows))
    for alert_id, settings in settings_by_id.items():
        rows[alert_id].show_copy_settings(settings)
    return set(settings_by_id)


def _copied_row_settings(view: PlatformAlertConfigurationView) -> dict[str, Any]:
    """`_row_settings`, with the insight row settings a copy holds as stored. A copy made before it held
    one keeps the row's, rather than a default."""
    settings = _row_settings(view)
    for key in INSIGHT_ROW_SETTINGS:
        if key in view.source_config:
            settings[key] = view.source_config[key]
        else:
            del settings[key]
    return settings


def legacy_alert(*, team_id: int, alert_id: UUID) -> AlertConfiguration | None:
    """An alert's insight row, with its copy's settings when the platform owns it."""
    alert = (
        AlertConfiguration.objects.select_related("insight", "team", "threshold", "created_by")
        # A firing's card names the insight's tags. Prefetched with the alert, because a reverse
        # many-to-many cannot be selected, and the read would otherwise be its own round trip
        # inside the window the check holds its admission slot.
        .prefetch_related("insight__tagged_items__tag")
        .filter(team_id=team_id, id=alert_id)
        .first()
    )
    if alert is not None:
        show_copy_settings([alert])
    return alert
