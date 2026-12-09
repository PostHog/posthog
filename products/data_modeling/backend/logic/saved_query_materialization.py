import functools
from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from django.db import transaction
from django.db.models import Q, QuerySet

import structlog

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import User
from posthog.models.activity_logging.activity_log import Change, Detail, Trigger, log_activity

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.data_modeling.backend.facade.contracts import (
    ENDPOINT_VIEW_REFUSAL,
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
from products.data_modeling.backend.logic.saved_query_reads import (
    downstream_saved_query_ids,
    get_saved_query_columns,
    reachable_node_ids,
    upstream_saved_query_ids,
)
from products.data_modeling.backend.logic.schedule_reconcile import check_saved_query_frequency_target
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.node import Node, NodeType

if TYPE_CHECKING:
    from posthog.schema import HogQLQueryModifiers

    from posthog.hogql.database.database import Database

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
    _refuse_endpoint_view(saved_query)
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
    _refuse_endpoint_view(saved_query)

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
    _save_materialization(saved_query, is_materialized=True)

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


def _refuse_endpoint_view(saved_query: DataWarehouseSavedQuery) -> None:
    if saved_query.origin == DataWarehouseSavedQuery.Origin.ENDPOINT:
        raise MaterializationRefusedError(ENDPOINT_VIEW_REFUSAL)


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
    _unchanged_since_read(saved_query).update(incremental_config=previous)
    saved_query.incremental_config = previous


def _unchanged_since_read(saved_query: DataWarehouseSavedQuery) -> "QuerySet[DataWarehouseSavedQuery]":
    config = saved_query.incremental_config
    same_config = Q(incremental_config__isnull=True) if config is None else Q(incremental_config=config)
    return DataWarehouseSavedQuery.objects.filter(same_config, pk=saved_query.pk, query=saved_query.query)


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


@frozen
class _WarehouseJoinSources:
    source_tables: set[str]
    field_names: set[str]


def _warehouse_join_sources(team_id: int, target_table_names: set[str]) -> _WarehouseJoinSources:
    from products.data_tools.backend.facade.models import DataWarehouseJoin

    joins = list(
        DataWarehouseJoin.objects.filter(team_id=team_id)
        .exclude(deleted=True)
        .values_list("source_table_name", "joining_table_name", "field_name")
    )
    if not joins:
        return _WarehouseJoinSources(source_tables=set(), field_names=set())

    by_target: dict[str, list[tuple[str, str]]] = {}
    for source_table_name, joining_table_name, field_name in joins:
        if source_table_name and joining_table_name and field_name:
            by_target.setdefault(joining_table_name, []).append((source_table_name, field_name))

    seen_targets: set[str] = set()
    frontier = set(target_table_names)
    source_tables: set[str] = set()
    field_names: set[str] = set()
    while frontier:
        batch = frontier - seen_targets
        if not batch:
            break
        seen_targets.update(batch)
        next_targets: set[str] = set()
        for target in batch:
            for source_table_name, field_name in by_target.get(target, ()):
                source_tables.add(source_table_name)
                field_names.add(field_name)
                next_targets.add(source_table_name)
        frontier = next_targets - seen_targets
    return _WarehouseJoinSources(source_tables=source_tables, field_names=field_names)


def _saved_query_references_field(sql: str | None, field_names: set[str]) -> bool:
    if not sql or not field_names:
        return False

    from posthog.hogql import ast
    from posthog.hogql.parser import parse_select
    from posthog.hogql.visitor import TraversingVisitor

    folded_fields = {name.lower() for name in field_names}

    class _FieldChainFinder(TraversingVisitor):
        def __init__(self) -> None:
            super().__init__()
            self.matched = False

        def visit_field(self, node: ast.Field) -> None:
            if not self.matched and any(isinstance(part, str) and part.lower() in folded_fields for part in node.chain):
                self.matched = True

    try:
        parsed = parse_select(sql)
    except Exception:
        sql_lower = sql.lower()
        return any(name in sql_lower for name in folded_fields)

    finder = _FieldChainFinder()
    finder.visit(parsed)
    return finder.matched


@frozen
class _ResolutionCache:
    database: "Database"
    modifiers: "HogQLQueryModifiers"


def _sql_references_link_origin(sql: str, origin_table_names: set[str], is_dag_candidate: bool) -> bool:
    if is_dag_candidate:
        return True
    if not origin_table_names:
        return False

    import re

    from posthog.hogql import ast
    from posthog.hogql.parser import parse_select
    from posthog.hogql.visitor import TraversingVisitor

    folded_origins = {name.lower() for name in origin_table_names}

    class _TableRefFinder(TraversingVisitor):
        def __init__(self) -> None:
            super().__init__()
            self.tables: set[str] = set()

        def visit_join_expr(self, node: ast.JoinExpr) -> None:
            if isinstance(node.table, ast.Field):
                chain = [str(part).lower() for part in node.table.chain]
                if chain:
                    self.tables.add(".".join(chain))
                    self.tables.add(chain[-1])
            super().visit_join_expr(node)

    try:
        parsed = parse_select(sql)
    except Exception:
        sql_lower = sql.lower()
        return any(
            re.search(rf"(?<![a-z0-9_]){re.escape(origin)}(?![a-z0-9_])", sql_lower) for origin in folded_origins
        )

    finder = _TableRefFinder()
    finder.visit(parsed)
    return bool(finder.tables & folded_origins)


def _saved_query_resolves_to_warehouse_tables(
    team_id: int,
    sql: str,
    target_table_names: set[str],
    join_field_names: set[str],
    link_origin_tables: set[str],
    is_dag_candidate: bool,
    resolution_cache: list[_ResolutionCache],
) -> bool:
    from posthog.hogql import ast
    from posthog.hogql.context import HogQLContext
    from posthog.hogql.database.database import Database
    from posthog.hogql.modifiers import create_default_modifiers_for_team
    from posthog.hogql.parser import parse_select
    from posthog.hogql.resolver import resolve_types
    from posthog.hogql.visitor import TraversingVisitor

    from posthog.models import Team
    from posthog.models.property.util import S3TableVisitor

    if not resolution_cache:
        team = Team.objects.get(id=team_id)
        modifiers = create_default_modifiers_for_team(team)
        database = Database.create_for(team_id, modifiers=modifiers, bypass_warehouse_access_control=True)
        resolution_cache.append(_ResolutionCache(database=database, modifiers=modifiers))

    cached = resolution_cache[0]

    def _collect_s3_tables(expr: ast.SelectQuery | ast.SelectSetQuery) -> set[str]:
        context = HogQLContext(
            team_id=team_id,
            enable_select_queries=True,
            database=cached.database,
            modifiers=cached.modifiers,
        )
        resolved = resolve_types(expr, context, dialect="clickhouse")
        visitor = S3TableVisitor(context)
        visitor.visit(resolved)
        return visitor.tables

    try:
        return bool(_collect_s3_tables(parse_select(sql)) & target_table_names)
    except Exception:
        pass

    # Deselecting or hiding a leaf column fails full resolution; truncating at the deepest join hop keeps chained links intact.
    folded_fields = {name.lower() for name in join_field_names}

    class _TruncateJoinChains(TraversingVisitor):
        def visit_field(self, node: ast.Field) -> None:
            last_match: int | None = None
            for index, part in enumerate(node.chain[:-1]):
                if isinstance(part, str) and part.lower() in folded_fields:
                    last_match = index
            if last_match is not None:
                node.chain = node.chain[: last_match + 1]

    try:
        truncated = parse_select(sql)
        _TruncateJoinChains().visit(truncated)
        return bool(_collect_s3_tables(truncated) & target_table_names)
    except Exception:
        return _sql_references_link_origin(sql, link_origin_tables | target_table_names, is_dag_candidate)


def _downstream_saved_queries_for_warehouse_table(team_id: int, table_id: UUID) -> set[UUID]:
    from products.warehouse_sources.backend.facade.api import warehouse_table_lookup_names

    table_names = warehouse_table_lookup_names(team_id, table_id)
    if not table_names:
        return set()
    source_node_ids = {
        str(node_id)
        for node_id in Node.objects.filter(team_id=team_id, type=NodeType.TABLE)
        .filter(Q(properties__warehouse_table_id=str(table_id)) | Q(name__in=table_names))
        .values_list("id", flat=True)
    }
    saved_query_ids: set[UUID] = set()
    if source_node_ids:
        reached = reachable_node_ids(team_id, source_node_ids, upstream=False, max_depth=None)
        if reached:
            saved_query_ids.update(
                Node.objects.filter(team_id=team_id, id__in=reached, saved_query_id__isnull=False).values_list(
                    "saved_query_id", flat=True
                )
            )

    seen_table_names: set[str] = set()
    frontier_names = set(table_names)

    join_sources = _warehouse_join_sources(team_id, table_names)
    if join_sources.field_names:
        candidate_ids: set[UUID] = set()
        if join_sources.source_tables:
            join_node_ids = {
                str(node_id)
                for node_id in Node.objects.filter(
                    team_id=team_id, type=NodeType.TABLE, name__in=join_sources.source_tables
                ).values_list("id", flat=True)
            }
            if join_node_ids:
                reached_from_joins = reachable_node_ids(team_id, join_node_ids, upstream=False, max_depth=None)
                if reached_from_joins:
                    candidate_ids.update(
                        Node.objects.filter(
                            team_id=team_id, id__in=reached_from_joins, saved_query_id__isnull=False
                        ).values_list("saved_query_id", flat=True)
                    )
        candidate_queries = (
            DataWarehouseSavedQuery.objects.filter(team_id=team_id)
            .filter(
                Q(id__in=candidate_ids)
                | Q(is_materialized=True)
                | Q(table_id__isnull=False)
                | Q(incremental_state__isnull=False)
            )
            .exclude(deleted=True)
            .exclude(id__in=saved_query_ids)
            .select_related("table")
            .only("id", "name", "query", "table__name")
        )
        resolution_cache: list[_ResolutionCache] = []
        for saved_query in candidate_queries:
            query_dict = saved_query.query or {}
            sql = query_dict.get("query") if isinstance(query_dict, dict) else None
            if (
                sql
                and _saved_query_references_field(sql, join_sources.field_names)
                and _saved_query_resolves_to_warehouse_tables(
                    team_id,
                    sql,
                    table_names,
                    join_sources.field_names,
                    join_sources.source_tables,
                    saved_query.id in candidate_ids,
                    resolution_cache,
                )
            ):
                saved_query_ids.add(saved_query.id)
                saved_query_ids.update(downstream_saved_query_ids(team_id, saved_query.id))
                frontier_names.add(saved_query.name)
                if saved_query.table is not None:
                    frontier_names.add(saved_query.table.name)

    while frontier_names:
        batch_names = frontier_names - seen_table_names
        if not batch_names:
            break
        seen_table_names.update(batch_names)
        external_table_filter = Q()
        for name in batch_names:
            external_table_filter |= Q(external_tables__contains=[name])

        matched = list(
            DataWarehouseSavedQuery.objects.filter(team_id=team_id)
            .filter(external_table_filter)
            .exclude(deleted=True)
            .select_related("table")
            .only("id", "name", "table__name")
        )
        next_names: set[str] = set()
        for saved_query in matched:
            if saved_query.id not in saved_query_ids:
                saved_query_ids.add(saved_query.id)
                saved_query_ids.update(downstream_saved_query_ids(team_id, saved_query.id))
            next_names.add(saved_query.name)
            if saved_query.table is not None:
                next_names.add(saved_query.table.name)
        frontier_names = next_names - seen_table_names

    return saved_query_ids


def _schedule_trino_alias_invalidation(team_id: int) -> None:
    from asgiref.sync import async_to_sync

    from products.managed_warehouse.backend.facade.api import get_org_id_for_team, has_provisioned_warehouse
    from products.managed_warehouse.backend.facade.client import request_model_alias_reconciliation

    try:
        org_id = get_org_id_for_team(team_id)
        if org_id is None or not has_provisioned_warehouse(org_id):
            return
        async_to_sync(request_model_alias_reconciliation)(team_id, None)
    except Exception as error:
        capture_exception(error)
        logger.warning(
            "failed_to_schedule_trino_alias_invalidation",
            team_id=team_id,
            error=str(error),
        )


def downstream_saved_queries_for_warehouse_table(team_id: int, table_id: UUID | None) -> set[UUID]:
    """Return saved-query IDs that depend on `table_id`, including via warehouse joins."""
    if table_id is None:
        return set()
    return _downstream_saved_queries_for_warehouse_table(team_id, table_id)


def invalidate_materializations_for_saved_queries(team_id: int, saved_query_ids: Collection[UUID]) -> int:
    """Drop stale materialized backing tables for the given saved-query IDs.

    Leaves `is_materialized` and the DAG cadence intact so HogQL falls back to live query evaluation
    immediately and the next scheduled run rebuilds the materialized table from the updated upstream.
    """
    if not saved_query_ids:
        return 0

    invalidated = 0
    has_materialized_downstream = False
    with transaction.atomic():
        queries = (
            DataWarehouseSavedQuery.objects.select_for_update(of=("self",))
            .filter(team_id=team_id, id__in=saved_query_ids)
            .filter(Q(table_id__isnull=False) | Q(incremental_state__isnull=False) | Q(is_materialized=True))
            .exclude(deleted=True)
            .select_related("table")
        )
        for saved_query in queries:
            has_materialized_downstream = True
            if saved_query.table is not None:
                saved_query.table.soft_delete(delete_joins=False)
            if (
                saved_query.table_id is not None
                or saved_query.incremental_state is not None
                or saved_query.last_run_at is not None
                or saved_query.status is not None
            ):
                saved_query.table_id = None
                saved_query.incremental_state = None
                saved_query.last_run_at = None
                saved_query.status = None
                saved_query.save(update_fields=["table_id", "incremental_state", "last_run_at", "status", "updated_at"])
                invalidated += 1
    if has_materialized_downstream:
        transaction.on_commit(functools.partial(_schedule_trino_alias_invalidation, team_id))
    return invalidated


def invalidate_materializations_for_warehouse_table(team_id: int, table_id: UUID | None) -> int:
    """Drop stale materialized backing tables downstream of a warehouse table whose masks changed.

    Leaves `is_materialized` and the DAG cadence intact so HogQL falls back to live query evaluation
    over the upstream table immediately and the next scheduled run rebuilds the materialized table
    from the masked data.
    """
    return invalidate_materializations_for_saved_queries(
        team_id, downstream_saved_queries_for_warehouse_table(team_id, table_id)
    )


def saved_query_blocked_by_mask_rebuild(team_id: int, saved_query_id: UUID, job_id: str | None) -> bool:
    """True when an upstream warehouse table has a pending mask rebuild or rebuilt after this job started."""
    from products.data_modeling.backend.models.data_modeling_job import DataModelingJob
    from products.warehouse_sources.backend.facade.api import (
        invalidated_saved_query_cutoffs,
        warehouse_table_ids_with_mask_rebuild_state,
    )

    mask_states = warehouse_table_ids_with_mask_rebuild_state(team_id)
    direct_cutoffs = invalidated_saved_query_cutoffs(team_id)
    if not mask_states and not direct_cutoffs:
        return False

    job_created_at: datetime | None = None
    if job_id:
        try:
            parsed_job_id = UUID(str(job_id))
        except ValueError:
            parsed_job_id = None
        if parsed_job_id is not None:
            job_created_at = (
                DataModelingJob.objects.filter(team_id=team_id, id=parsed_job_id)
                .values_list("created_at", flat=True)
                .first()
            )

    direct_cutoff = direct_cutoffs.get(saved_query_id)
    if direct_cutoff is not None and (job_created_at is None or direct_cutoff >= job_created_at):
        return True

    for state in mask_states:
        if not state.pending and not (
            state.rebuilt_at is not None and (job_created_at is None or state.rebuilt_at >= job_created_at)
        ):
            continue
        if saved_query_id in _downstream_saved_queries_for_warehouse_table(team_id, state.table_id):
            return True
    return False


@frozen
class _TrinoDependencyState:
    required_cutoff_by_sq: dict[UUID, datetime | None]
    sanitized_at_by_sq: dict[UUID, datetime | None]


def _affected_materialized_parents_by_saved_query(team_id: int, affected_ids: set[UUID]) -> dict[UUID, set[UUID]]:
    if not affected_ids:
        return {}
    rows = list(
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id__in=affected_ids)
        .exclude(deleted=True)
        .select_related("table")
        .only("id", "name", "is_materialized", "external_tables", "table__name")
    )
    materialized_ids = {row.id for row in rows if row.is_materialized}
    id_by_name: dict[str, UUID] = {}
    for row in rows:
        id_by_name[row.name] = row.id
        if row.table is not None:
            id_by_name[row.table.name] = row.id

    direct_ext_parents: dict[UUID, set[UUID]] = {}
    for row in rows:
        direct_ext_parents[row.id] = {
            parent_id
            for name in (row.external_tables or [])
            if isinstance(name, str) and (parent_id := id_by_name.get(name)) is not None and parent_id != row.id
        }

    parents_by_sq: dict[UUID, set[UUID]] = {sq_id: set() for sq_id in affected_ids}
    for row in rows:
        dag_parents = set(upstream_saved_query_ids(team_id, row.id)) & materialized_ids
        ext_ancestors: set[UUID] = set()
        frontier = set(direct_ext_parents.get(row.id, ()))
        while frontier:
            parent_id = frontier.pop()
            if parent_id == row.id or parent_id in ext_ancestors:
                continue
            ext_ancestors.add(parent_id)
            frontier.update(direct_ext_parents.get(parent_id, set()) - ext_ancestors)
        parents_by_sq[row.id] = dag_parents | (ext_ancestors & materialized_ids)
    return parents_by_sq


def _trino_dependency_cutoff_and_sanitized_at(team_id: int, target_saved_query_ids: set[UUID]) -> _TrinoDependencyState:
    """Compute per-saved-query Trino readiness cutoffs including materialized upstream dependencies."""
    from products.data_modeling.backend.models.data_modeling_job import DataModelingJob
    from products.managed_warehouse.backend.facade.api import source_schema_trino_ready_at
    from products.warehouse_sources.backend.facade.api import (
        invalidated_saved_query_cutoffs,
        warehouse_table_ids_with_mask_rebuild_state,
    )

    if not target_saved_query_ids:
        return _TrinoDependencyState(required_cutoff_by_sq={}, sanitized_at_by_sq={})
    mask_states = warehouse_table_ids_with_mask_rebuild_state(team_id)
    direct_cutoffs = invalidated_saved_query_cutoffs(team_id)
    if not mask_states and not direct_cutoffs:
        return _TrinoDependencyState(required_cutoff_by_sq={}, sanitized_at_by_sq={})

    source_ready_by_sq: dict[UUID, datetime | None] = {}
    for sq_id, direct_cutoff in direct_cutoffs.items():
        affected_for_sq = {sq_id} | downstream_saved_query_ids(team_id, sq_id)
        if not (affected_for_sq & target_saved_query_ids):
            continue
        for affected_sq_id in affected_for_sq:
            if affected_sq_id not in source_ready_by_sq:
                source_ready_by_sq[affected_sq_id] = direct_cutoff
            else:
                existing = source_ready_by_sq[affected_sq_id]
                if existing is not None and direct_cutoff > existing:
                    source_ready_by_sq[affected_sq_id] = direct_cutoff
    for state in mask_states:
        downstream = _downstream_saved_queries_for_warehouse_table(team_id, state.table_id)
        if not (downstream & target_saved_query_ids):
            continue
        trino_ready_at: datetime | None = None
        if not state.pending and state.rebuilt_at is not None:
            trino_ready_at = source_schema_trino_ready_at(
                team_id=team_id, schema_id=state.schema_id, after=state.rebuilt_at
            )
        for saved_query_id in downstream:
            if saved_query_id not in source_ready_by_sq:
                source_ready_by_sq[saved_query_id] = trino_ready_at
            elif trino_ready_at is None or source_ready_by_sq[saved_query_id] is None:
                source_ready_by_sq[saved_query_id] = None
            else:
                existing = source_ready_by_sq[saved_query_id]
                if existing is not None and trino_ready_at > existing:
                    source_ready_by_sq[saved_query_id] = trino_ready_at

    if not source_ready_by_sq:
        return _TrinoDependencyState(required_cutoff_by_sq={}, sanitized_at_by_sq={})

    affected_ids = set(source_ready_by_sq.keys())
    parents_by_sq = _affected_materialized_parents_by_saved_query(team_id, affected_ids)

    completed_jobs_by_sq: dict[UUID, list[tuple[datetime, datetime]]] = {}
    for sq_id, created_at, last_run_at, updated_at in (
        DataModelingJob.objects.filter(
            team_id=team_id,
            saved_query_id__in=affected_ids,
            engine=DataModelingJob.Engine.MANAGED_WAREHOUSE,
            status=DataModelingJob.Status.COMPLETED,
        )
        .order_by("created_at")
        .values_list("saved_query_id", "created_at", "last_run_at", "updated_at")
    ):
        if sq_id is not None and created_at is not None:
            finished_at = last_run_at or updated_at or created_at
            completed_jobs_by_sq.setdefault(sq_id, []).append((created_at, finished_at))

    sanitized_at_by_sq: dict[UUID, datetime | None] = dict.fromkeys(affected_ids)
    required_cutoff_by_sq: dict[UUID, datetime | None] = dict.fromkeys(affected_ids)

    for _ in range(len(affected_ids)):
        changed = False
        for sq_id in affected_ids:
            cutoff = source_ready_by_sq[sq_id]
            if cutoff is not None:
                for parent_id in parents_by_sq.get(sq_id, ()):
                    parent_sanitized = sanitized_at_by_sq.get(parent_id)
                    if parent_sanitized is None:
                        cutoff = None
                        break
                    if parent_sanitized > cutoff:
                        cutoff = parent_sanitized
            required_cutoff_by_sq[sq_id] = cutoff
            if cutoff is None or sanitized_at_by_sq[sq_id] is not None:
                continue
            eligible_finishes = [
                job_finished_at
                for job_created_at, job_finished_at in completed_jobs_by_sq.get(sq_id, ())
                if job_created_at >= cutoff
            ]
            if eligible_finishes:
                sanitized_at_by_sq[sq_id] = min(eligible_finishes)
                changed = True
        if not changed:
            break

    return _TrinoDependencyState(
        required_cutoff_by_sq=required_cutoff_by_sq,
        sanitized_at_by_sq=sanitized_at_by_sq,
    )


def saved_query_blocked_for_trino_by_mask_rebuild(team_id: int, saved_query_id: UUID, job_id: str | None) -> bool:
    """True when an upstream source or materialized dependency is not yet sanitized in Trino for this job."""
    from products.data_modeling.backend.models.data_modeling_job import DataModelingJob

    dependency_state = _trino_dependency_cutoff_and_sanitized_at(team_id, {saved_query_id})
    if saved_query_id not in dependency_state.required_cutoff_by_sq:
        return False
    required_cutoff = dependency_state.required_cutoff_by_sq[saved_query_id]
    if required_cutoff is None:
        return True

    job_created_at: datetime | None = None
    if job_id:
        try:
            parsed_job_id = UUID(str(job_id))
        except ValueError:
            parsed_job_id = None
        if parsed_job_id is not None:
            job_created_at = (
                DataModelingJob.objects.filter(team_id=team_id, id=parsed_job_id)
                .values_list("created_at", flat=True)
                .first()
            )
    return job_created_at is None or job_created_at < required_cutoff


def trino_invalidated_saved_query_ids(team_id: int, saved_query_ids: Collection[UUID]) -> set[UUID]:
    """Saved queries whose managed Trino copy must be unpublished until rebuilt from sanitized Trino dependencies."""
    target_ids = set(saved_query_ids)
    dependency_state = _trino_dependency_cutoff_and_sanitized_at(team_id, target_ids)
    return {
        sq_id
        for sq_id in target_ids
        if sq_id in dependency_state.sanitized_at_by_sq and dependency_state.sanitized_at_by_sq[sq_id] is None
    }
