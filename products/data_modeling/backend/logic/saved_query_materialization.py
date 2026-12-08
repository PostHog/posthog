from collections.abc import Callable, Mapping
from datetime import timedelta
from enum import Enum
from typing import Any, Literal
from uuid import UUID

from django.db import transaction
from django.db.models import Q, QuerySet

import structlog

from posthog.exceptions_capture import capture_exception
from posthog.models import User
from posthog.models.activity_logging.activity_log import Change, Detail, Trigger, log_activity

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.data_modeling.backend.facade.contracts import (
    IncrementalConfig,
    IncrementalConfigRefusedError,
    MaterializationFailedError,
    MaterializationForbiddenError,
    MaterializationRefusedError,
    SavedQueryFrequencyBounds,
    SavedQueryNotFoundError,
    SchedulingUnavailableError,
    UnsatisfiableFrequencyError,
    UnsupportedFrequencyTargetError,
)
from products.data_modeling.backend.logic.incremental_eligibility import (
    check_incremental_eligibility,
    definition_database,
)
from products.data_modeling.backend.logic.node_frequency import (
    declared_targets_by_saved_query,
    declared_targets_from_nodes,
    saved_query_target_bounds,
)
from products.data_modeling.backend.logic.read_access import assert_user_can_read_saved_query
from products.data_modeling.backend.logic.saved_query_dag_sync import materializes, update_node_type
from products.data_modeling.backend.logic.saved_query_reads import get_saved_query_columns
from products.data_modeling.backend.logic.schedule_reconcile import check_saved_query_frequency_target
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.node import Node, NodeType

logger = structlog.get_logger(__name__)

VisibleBlockerNames = Callable[[SavedQueryFrequencyBounds], Mapping[str, str]]

MANAGED_VIEWSET_REFUSAL = "Cannot materialize a query from a managed viewset."
MANAGED_VIEWSET_REVERT_REFUSAL = "Cannot revert materialization of a query from a managed viewset."
STILL_MATERIALIZING_MESSAGE = (
    "Materialization could not be fully turned off: the view is still scheduled to refresh. Try again."
)
MATERIALIZATION_DISABLED_ACTIVITY = "materialization_disabled"
EDIT_ACCESS_REFUSAL = "You need edit access to this view to materialize it."
LINEAGE_CHANGED_REFUSAL = "This view's lineage changed while we were setting it up. Reopen it and pick a cadence again."
MATERIALIZATION_FAILED_MESSAGE = "Materialization failed. Please try again or contact support."
MATERIALIZATION_ENABLED_ACTIVITY = "materialization_enabled"
SAVED_QUERY_ACTIVITY_SCOPE = "DataWarehouseSavedQuery"
VIEW_CHANGED_REFUSAL = "This view changed while we were setting it up. Try again."


class KeepIncrementalConfig(Enum):
    KEEP = "keep"


KEEP_INCREMENTAL_CONFIG = KeepIncrementalConfig.KEEP
IncrementalConfigUpdate = IncrementalConfig | None | Literal[KeepIncrementalConfig.KEEP]


def enable_saved_query_materialization(
    team_id: int,
    saved_query_id: UUID | str,
    *,
    user: User,
    frequency_target: timedelta | None,
    visible_blocker_names: VisibleBlockerNames,
    was_impersonated: bool,
    incremental_config: IncrementalConfigUpdate = KEEP_INCREMENTAL_CONFIG,
    trigger: Trigger | None = None,
) -> None:
    """Materialize a saved query at the given cadence and start its first run."""
    saved_query = _live_saved_query(team_id, saved_query_id)
    _enable_materialization(
        saved_query,
        user=user,
        frequency_target=frequency_target,
        visible_blocker_names=visible_blocker_names,
        was_impersonated=was_impersonated,
        incremental_config=incremental_config,
        trigger=trigger,
    )


def disable_saved_query_materialization(
    team_id: int, saved_query_id: UUID | str, *, user: User, was_impersonated: bool, trigger: Trigger | None = None
) -> None:
    """Turn a materialized saved query back into a plain view: drop its table and its refresh schedule."""
    saved_query = _live_saved_query(team_id, saved_query_id)
    if saved_query.managed_viewset_id is not None:
        raise MaterializationRefusedError(MANAGED_VIEWSET_REVERT_REFUSAL)
    _require_edit_access(saved_query, user)

    with transaction.atomic():
        saved_query.revert_materialization(delete_joins=False)
        _mark_nodes_ephemeral(saved_query)
        saved_query.refresh_from_db()
        if _still_materializing(saved_query):
            raise MaterializationFailedError(STILL_MATERIALIZING_MESSAGE)

        log_activity(
            organization_id=saved_query.team.organization_id,
            team_id=saved_query.team_id,
            user=user,
            was_impersonated=was_impersonated,
            item_id=saved_query.id,
            scope=SAVED_QUERY_ACTIVITY_SCOPE,
            activity=MATERIALIZATION_DISABLED_ACTIVITY,
            detail=Detail(name=saved_query.name, trigger=trigger),
        )


def _live_saved_query(team_id: int, saved_query_id: UUID | str) -> DataWarehouseSavedQuery:
    saved_query = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id=saved_query_id).exclude(deleted=True).first()
    )
    if saved_query is None:
        raise SavedQueryNotFoundError(f"Saved query {saved_query_id} not found for team {team_id}")
    return saved_query


def _mark_nodes_ephemeral(saved_query: DataWarehouseSavedQuery) -> None:
    # set data modeling node type to view
    try:
        update_node_type(saved_query, NodeType.VIEW)
    except Exception as e:
        capture_exception(e)
        logger.exception("Failed to update node type to view", saved_query_name=saved_query.name)
        raise MaterializationFailedError(STILL_MATERIALIZING_MESSAGE) from e


def saved_query_still_materializes(team_id: int, saved_query_id: UUID | str) -> bool:
    """Whether the saved query asks to materialize, has a matview node, or keeps a frequency target."""
    try:
        return _still_materializing(_live_saved_query(team_id, saved_query_id))
    except SavedQueryNotFoundError:
        return False


def _still_materializing(saved_query: DataWarehouseSavedQuery) -> bool:
    nodes = list(Node.objects.filter(team_id=saved_query.team_id, saved_query=saved_query))
    return (
        materializes(saved_query)
        or any(node.type == NodeType.MAT_VIEW for node in nodes)
        or bool(declared_targets_from_nodes(nodes))
    )


def _enable_materialization(
    saved_query: DataWarehouseSavedQuery,
    *,
    user: User,
    frequency_target: timedelta | None,
    visible_blocker_names: VisibleBlockerNames,
    was_impersonated: bool,
    incremental_config: IncrementalConfigUpdate,
    trigger: Trigger | None,
) -> None:
    if saved_query.managed_viewset_id is not None:
        raise MaterializationRefusedError(MANAGED_VIEWSET_REFUSAL)

    _require_edit_access(saved_query, user)
    assert_user_can_read_saved_query(saved_query, user)

    if frequency_target is not None:
        # Ask before writing, so the ordinary refusal never has to be undone below. Names only
        # what this caller may read, matching the bounds payload — otherwise one rejected
        # materialize reads back a node they were never shown.
        _refuse_a_cadence_the_lineage_forbids(saved_query, frequency_target, visible_blocker_names)

    previous_target = declared_targets_by_saved_query(saved_query.team_id, [saved_query.pk]).get(str(saved_query.pk))
    previously_materialized = saved_query.is_materialized
    previous_incremental_config = saved_query.incremental_config
    if incremental_config is not KEEP_INCREMENTAL_CONFIG:
        _store_incremental_config(saved_query, incremental_config, user)
    # The read check above passed for the query read before it. A query edit holds the same row lock and rechecks
    # its query when the view is materialized, so the edit either lands first and refuses this enable, or follows it.
    with transaction.atomic():
        unchanged = _unchanged_since_read(saved_query).select_for_update(no_key=True).exists()
        if unchanged:
            _save_materialization(saved_query, is_materialized=True)
    if not unchanged:
        if incremental_config is not KEEP_INCREMENTAL_CONFIG:
            _restore_incremental_config(saved_query, previous_incremental_config)
        raise MaterializationRefusedError(VIEW_CHANGED_REFUSAL)

    def restore_previous_state() -> None:
        _save_materialization(saved_query, is_materialized=previously_materialized)
        if incremental_config is not KEEP_INCREMENTAL_CONFIG:
            _restore_incremental_config(saved_query, previous_incremental_config)

    # If this fails, it will set is_materialized = False
    try:
        saved_query.schedule_materialization(
            frequency_target=frequency_target, trigger_immediate_run=True, triggered_by_id=user.pk
        )
    except (UnsatisfiableFrequencyError, UnsupportedFrequencyTargetError) as error:
        # The check above already refused every cadence the lineage forbids, so reaching here
        # means the lineage moved mid-request. Say so plainly rather than forwarding a message
        # built from unredacted names. `schedule_materialization` re-raises these without
        # applying its disable-on-failure contract, and this action is not inside an atomic
        # block, so undo the enable by hand: otherwise the 400 leaves is_materialized=True
        # behind and the UI reads the rejection as a success.
        restore_previous_state()
        raise MaterializationRefusedError(LINEAGE_CHANGED_REFUSAL) from error
    except SchedulingUnavailableError as error:
        # Temporal was unreachable, so nothing changed on its side. Put the row back as it was:
        # a query that was materialized keeps its schedule, and a new one stays off.
        restore_previous_state()
        raise MaterializationFailedError(MATERIALIZATION_FAILED_MESSAGE) from error

    # Refresh from DB to check if schedule_materialization set is_materialized = False on failure
    saved_query.refresh_from_db()
    if saved_query.is_materialized is False:
        raise MaterializationFailedError(MATERIALIZATION_FAILED_MESSAGE)

    _mark_nodes_materialized(saved_query)
    _log_materialization_enabled(
        saved_query,
        user=user,
        was_impersonated=was_impersonated,
        previous_target=previous_target,
        frequency_target=frequency_target,
        trigger=trigger,
    )


def _require_edit_access(saved_query: DataWarehouseSavedQuery, user: User) -> None:
    access = UserAccessControl(user=user, team=saved_query.team)
    if not access.check_access_level_for_object(saved_query, "editor"):
        raise MaterializationForbiddenError(EDIT_ACCESS_REFUSAL)


def _refuse_a_cadence_the_lineage_forbids(
    saved_query: DataWarehouseSavedQuery,
    frequency_target: timedelta,
    visible_blocker_names: VisibleBlockerNames,
) -> None:
    bounds = saved_query_target_bounds(saved_query.team_id, saved_query.pk)
    try:
        check_saved_query_frequency_target(
            saved_query,
            frequency_target,
            visible_names=visible_blocker_names(bounds) if bounds else {},
        )
    except (UnsatisfiableFrequencyError, UnsupportedFrequencyTargetError) as error:
        raise MaterializationRefusedError(str(error)) from error


def _store_incremental_config(
    saved_query: DataWarehouseSavedQuery, incremental_config: IncrementalConfig | None, user: User
) -> None:
    if incremental_config is not None:
        _refuse_an_incremental_config_the_query_forbids(saved_query, incremental_config, user)
    stored = None if incremental_config is None else _stored_incremental_config(incremental_config)
    if not _unchanged_since_read(saved_query).update(incremental_config=stored):
        raise IncrementalConfigRefusedError(VIEW_CHANGED_REFUSAL)
    saved_query.incremental_config = stored


def _restore_incremental_config(saved_query: DataWarehouseSavedQuery, previous: dict[str, Any] | None) -> None:
    # A query edit after the store still restores, because the stored config was checked only against the old query.
    _with_stored_incremental_config(saved_query).update(incremental_config=previous)
    saved_query.incremental_config = previous


def _with_stored_incremental_config(saved_query: DataWarehouseSavedQuery) -> "QuerySet[DataWarehouseSavedQuery]":
    config = saved_query.incremental_config
    same_config = Q(incremental_config__isnull=True) if config is None else Q(incremental_config=config)
    return DataWarehouseSavedQuery.objects.filter(same_config, pk=saved_query.pk)


def _unchanged_since_read(saved_query: DataWarehouseSavedQuery) -> "QuerySet[DataWarehouseSavedQuery]":
    return _with_stored_incremental_config(saved_query).filter(query=saved_query.query)


def _refuse_an_incremental_config_the_query_forbids(
    saved_query: DataWarehouseSavedQuery, incremental_config: IncrementalConfig, user: User
) -> None:
    result = check_incremental_eligibility(
        (saved_query.query or {}).get("query") or "",
        incremental_config,
        column_types=get_saved_query_columns(saved_query.team_id, saved_query.pk),
        database=definition_database(saved_query.team_id, user=user),
    )
    if not result.eligible:
        raise IncrementalConfigRefusedError(" ".join(result.blockers), tuple(result.blocked_keys))


def _stored_incremental_config(incremental_config: IncrementalConfig) -> dict[str, Any]:
    return {
        "enabled": True,
        "incremental_key": incremental_config.incremental_key,
        "unique_key": list(incremental_config.unique_key),
        "lookback_seconds": incremental_config.lookback_seconds,
    }


def _save_materialization(saved_query: DataWarehouseSavedQuery, *, is_materialized: bool | None) -> None:
    saved_query.is_materialized = is_materialized
    saved_query.save(update_fields=["is_materialized"])


def _mark_nodes_materialized(saved_query: DataWarehouseSavedQuery) -> None:
    # set data modeling node type to matview
    try:
        update_node_type(saved_query, NodeType.MAT_VIEW)
    except Exception as e:
        capture_exception(e)
        logger.exception("Failed to update node type to matview", saved_query_name=saved_query.name)


def _log_materialization_enabled(
    saved_query: DataWarehouseSavedQuery,
    *,
    user: User,
    was_impersonated: bool,
    previous_target: timedelta | None,
    frequency_target: timedelta | None,
    trigger: Trigger | None,
) -> None:
    log_activity(
        organization_id=saved_query.team.organization_id,
        team_id=saved_query.team_id,
        user=user,
        was_impersonated=was_impersonated,
        item_id=saved_query.id,
        scope=SAVED_QUERY_ACTIVITY_SCOPE,
        activity=MATERIALIZATION_ENABLED_ACTIVITY,
        detail=Detail(
            name=saved_query.name,
            changes=[
                Change(
                    # The activity describer in the frontend keys cadence changes on this field name.
                    field="sync_frequency_interval",
                    action="changed",
                    type=SAVED_QUERY_ACTIVITY_SCOPE,
                    before=str(previous_target) if previous_target else None,
                    after=str(frequency_target),
                ),
            ],
            trigger=trigger,
        ),
    )
