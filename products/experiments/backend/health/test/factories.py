from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TypedDict

from products.experiments.backend.facade.contracts import ExperimentHealthFlagChangeKind
from products.experiments.backend.health.bucketing_changes import GroupTypeNames
from products.experiments.backend.health.context import (
    BillingLimits,
    ChangeWindow,
    ExposureEvents,
    FlagChange,
    FlagHistory,
    FlagHistoryNotChecked,
    FlagHistoryNotCheckedReason,
    HealthContext,
)
from products.feature_flags.backend.facade.edits import ConditionsChange, ReleaseCondition

EVENTS_LIMITED = BillingLimits(events_ends_at=datetime(2026, 12, 1, tzinfo=UTC), feature_flags_ends_at=None)
FEATURE_FLAGS_LIMITED = BillingLimits(events_ends_at=None, feature_flags_ends_at=datetime(2026, 12, 1, tzinfo=UTC))

# Tests set what their check reads with `dataclasses.replace`, so a new field of the context changes only this file.
RUNNING_CONTEXT = HealthContext(
    is_launched=True,
    is_running=True,
    has_ended=False,
    ended_at=None,
    is_paused=False,
    can_freeze_exposure=False,
    archived=False,
    team_timezone="Europe/Berlin",
    flag=None,
    can_read_flag_calls=True,
    flag_called=None,
    flag_called_during_run=None,
    flag_called_after_end=None,
    flag_last_called_at=None,
    other_experiments_on_flag=(),
    team_has_active_flag=None,
    billing_limits=None,
    baseline_variant_key=None,
    primary_metric_count=1,
    secondary_metric_count=0,
    hours_since_launch=72,
    hours_since_start=72,
    past_daily_calculation=False,
    daily_calculation_ends_at=None,
    metric_events=(),
    flag_calls_kept_shorter=True,
    warehouse_native_exposures=False,
    exposure_events=ExposureEvents(
        custom_event=None, required_flag_key="flag", variant_property="$feature_flag_response", flag_key_filters=()
    ),
    events_received={},
    exposure_properties_received={},
    exposure_cohorts=(),
    exposures=None,
    flag_history=None,
    condition_set_traffic=None,
    pause_history=None,
    primary_metric=None,
    secondary_metrics=None,
    only_count_matured_users=False,
    primary_metric_windows=None,
    excluded_variant_keys=frozenset(),
    metric_compiles=None,
    latest_calculation=None,
    exposure_filters_without_column=None,
    on_flag_rule=False,
    rule_since_launch=None,
)


class Status(TypedDict):
    is_launched: bool
    is_running: bool
    has_ended: bool


RUNNING: Status = {"is_launched": True, "is_running": True, "has_ended": False}
ENDED: Status = {"is_launched": True, "is_running": False, "has_ended": True}
DRAFT: Status = {"is_launched": False, "is_running": False, "has_ended": False}


def flag_history(
    changes: Sequence[FlagChange],
    *,
    start_date: datetime,
    exposed_before_first: bool | None = True,
    exposed_between: Mapping[ExperimentHealthFlagChangeKind, bool | None] | None = None,
    not_checked: FlagHistoryNotCheckedReason | None = None,
    release_conditions: tuple[ReleaseCondition, ...] | None = None,
    exposed_during_overrides: Mapping[ChangeWindow, bool | None] | None = None,
    exposed_units_before_last: Mapping[ExperimentHealthFlagChangeKind, int | None] | None = None,
    counts_groups: bool = False,
    group_type_names: GroupTypeNames | None = None,
) -> FlagHistory | FlagHistoryNotChecked:
    # Every change counts from the first, as when someone was exposed before it.
    if not_checked is not None:
        return FlagHistoryNotChecked(
            reason=not_checked,
            start_date=start_date,
            team_timezone="Europe/Berlin",
            changes=tuple(changes),
            group_type_names=group_type_names or {},
        )
    return FlagHistory(
        start_date=start_date,
        team_timezone="Europe/Berlin",
        changes=tuple(changes),
        group_type_names=group_type_names or {},
        counted_since=changes[0].changed_at if changes else None,
        exposed_before_first=exposed_before_first,
        exposed_between=exposed_between or {},
        release_conditions=release_conditions
        if release_conditions is not None
        else next((change.after for change in reversed(changes) if isinstance(change, ConditionsChange)), ()),
        exposed_during_overrides=exposed_during_overrides or {},
        counts_groups=counts_groups,
        exposed_units_before_last=exposed_units_before_last or {},
    )
