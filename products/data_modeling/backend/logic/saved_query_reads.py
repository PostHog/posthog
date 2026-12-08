"""Contract-shaped reads of saved queries for consumers outside this product."""

from collections.abc import Collection, Iterable
from datetime import datetime
from graphlib import TopologicalSorter
from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings
from django.db.models import Max
from django.db.models.fields.json import KeyTransform

from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.functions.prompt_jev import DECISION_FUNCTIONS, PromptJevFinder
from posthog.hogql.parser import parse_select

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.uuidt import UUIDT

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType

from ..facade.contracts import VIEW_ENGINE_ANNOTATIONS, SavedQueryDefinition, SavedQuerySummary, UpstreamTableRef
from ..models.data_modeling_job import (
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobRunMode,
    DataModelingJobStatus,
)
from ..models.datawarehouse_saved_query import DataWarehouseSavedQuery
from ..models.edge import Edge
from ..models.node import Node, NodeType
from .incremental import get_incremental_config
from .node_suspension import query_fingerprint
from .saved_query_freshness import saved_query_materialized_at
from .tier_run_report import MATERIALIZING_TYPES

POSTHOG_TABLE_ORIGIN = "posthog"
WAREHOUSE_TABLE_ID_PROPERTY = "warehouse_table_id"
SAVED_QUERY_ACTIVITY_SCOPE = "DataWarehouseSavedQuery"
UPDATED_ACTIVITY = "updated"
QUERY_FIELD = "query"

if TYPE_CHECKING:
    from products.access_control.backend.facade.user_access_control import AccessControlLevel, UserAccessControl


def _clickhouse_type(entry: object) -> str | None:
    """The stored ClickHouse type, reading a current dict entry keyed ``clickhouse`` or a legacy
    bare type string. None for anything else, so a column with no readable type is dropped."""
    if isinstance(entry, dict):
        entry = entry.get("clickhouse")
    return entry if isinstance(entry, str) else None


def get_saved_query_columns(team_id: int, saved_query_id: UUID | str) -> dict[str, str]:
    """Each column's ClickHouse type, including any ``Nullable()`` wrapper.

    Empty for a view that has not run yet, since the columns are only recorded once a run has
    established them. A caller must treat that as unknown rather than as having no columns.

    The ``columns`` map stores each value as a bare type string (legacy rows) or a dict keyed
    ``clickhouse`` (current rows); both are unwrapped here so a consumer reads a plain type string.
    """
    stored = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id=saved_query_id)
        .exclude(deleted=True)
        .values_list("columns", flat=True)
        .first()
    )
    return {name: type_ for name, entry in (stored or {}).items() if (type_ := _clickhouse_type(entry)) is not None}


def get_saved_query_summary(team_id: int, saved_query_id: UUID | str) -> SavedQuerySummary | None:
    """The saved query only if it still resolves, else None.

    Soft-deleted rows are excluded because ``soft_delete`` rewrites ``name`` to a tombstone -- a
    caller holding a stored reference must not query that name.
    """
    saved_query = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id=saved_query_id).exclude(deleted=True).first()
    )
    if saved_query is None:
        return None
    return SavedQuerySummary(
        id=str(saved_query.id),
        team_id=saved_query.team_id,
        name=saved_query.name,
        last_run_at=saved_query_materialized_at(saved_query),
    )


def all_saved_query_columns(team_id: int) -> dict[str, dict[str, str]]:
    """Each still-resolving saved query's columns, by id, unwrapped the way ``get_saved_query_columns`` does."""
    rows = DataWarehouseSavedQuery.objects.filter(team_id=team_id).exclude(deleted=True).values_list("id", "columns")
    return {
        str(saved_query_id): {
            name: type_ for name, entry in (stored or {}).items() if (type_ := _clickhouse_type(entry)) is not None
        }
        for saved_query_id, stored in rows
    }


def get_saved_query_sql(team_id: int, saved_query_id: UUID | str) -> str | None:
    """The HogQL text of the saved query exactly as stored, or None when it no longer resolves or
    stores no text. Soft-deleted rows are excluded for the reason ``get_saved_query_summary`` gives."""
    stored = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id=saved_query_id)
        .exclude(deleted=True)
        .values_list("query", flat=True)
        .first()
    )
    sql = stored.get("query") if isinstance(stored, dict) else None
    return sql if isinstance(sql, str) else None


def saved_query_data_revision(team_id: int, name: str) -> str | None:
    """A token that changes when the rows the named saved query returns can change: an edit to its
    HogQL, or a new materialization. None when no saved query in this team has this name."""
    saved_query = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, name=name)
        .exclude(deleted=True)
        .only("id", "team_id", "query", "last_run_at")
        .first()
    )
    if saved_query is None:
        return None
    materialized_at = saved_query_materialized_at(saved_query)
    return f"{query_fingerprint(saved_query.query) or ''}:{materialized_at.isoformat() if materialized_at else ''}"


def all_saved_query_names(team_id: int, *, ids: Collection[UUID] | None = None) -> dict[str, str]:
    """The current name of every saved query in this team that still resolves. One query."""
    saved_queries = DataWarehouseSavedQuery.objects.filter(team_id=team_id).exclude(deleted=True)
    if ids is not None:
        saved_queries = saved_queries.filter(id__in=ids)
    return {str(saved_query_id): name for saved_query_id, name in saved_queries.values_list("id", "name")}


def hogql_referenceable_saved_query_ids(team_id: int) -> frozenset[UUID]:
    """The saved queries every HogQL database of this team exposes by name, whatever its feature flags. One query."""
    saved_queries = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, managed_viewset__isnull=True)
        .exclude(deleted=True)
        .annotate(**{name: KeyTransform(key, "query") for key, name in VIEW_ENGINE_ANNOTATIONS.items()})
        .only("id", "team_id")
    )
    return frozenset(
        saved_query.id
        for saved_query in saved_queries
        if saved_query.stored_engine.referenceable_from_clickhouse.available
    )


def saved_query_definitions(team_id: int, *, ids: Collection[UUID] | None = None) -> list[SavedQueryDefinition]:
    """Every saved query in this team that still resolves, with its HogQL and whether its DAG node materializes.

    ``ids`` narrows the result to those saved queries.
    """
    saved_queries_in_team = DataWarehouseSavedQuery.objects.filter(team_id=team_id)
    if ids is not None:
        saved_queries_in_team = saved_queries_in_team.filter(id__in=ids)
    saved_queries = list(
        saved_queries_in_team.exclude(deleted=True)
        .only(
            "id",
            "name",
            "query",
            "is_test",
            "managed_viewset_id",
            "origin",
            "created_at",
            "created_by_id",
            "incremental_config",
        )
        .order_by("created_at", "id")
    )
    materializing_ids = set(
        Node.objects.filter(
            team_id=team_id,
            saved_query_id__in=[saved_query.id for saved_query in saved_queries],
            type__in=MATERIALIZING_TYPES,
        ).values_list("saved_query_id", flat=True)
    )
    return [_definition(saved_query, materializes=saved_query.id in materializing_ids) for saved_query in saved_queries]


def _definition(saved_query: DataWarehouseSavedQuery, *, materializes: bool) -> SavedQueryDefinition:
    hogql = (saved_query.query or {}).get("query") or ""
    return SavedQueryDefinition(
        id=saved_query.id,
        name=saved_query.name,
        hogql=hogql,
        materializes=materializes,
        is_test=saved_query.is_test,
        is_managed=saved_query.managed_viewset_id is not None,
        origin=saved_query.origin,
        created_at=saved_query.created_at,
        refreshes_incrementally=get_incremental_config(saved_query) is not None,
        calls_decision_functions=calls_decision_functions(hogql),
        created_by_id=saved_query.created_by_id,
    )


def calls_decision_functions(hogql: str) -> bool:
    """Whether the query calls `jev()` or `decide()`, assuming it does when the query does not parse."""
    lowered = hogql.lower()
    if not any(name in lowered for name in DECISION_FUNCTIONS):
        return False
    try:
        return PromptJevFinder.contains(parse_select(hogql))
    except BaseHogQLError:
        return True


def saved_query_ids_created_by(team_id: int, user_id: int, *, ids: Collection[str] | None = None) -> frozenset[UUID]:
    """The saved queries this user created, soft-deleted ones included. One query.

    ``ids`` narrows the lookup to those saved queries; ``None`` asks about every one. An id that is
    not a UUID matches nothing.
    """
    candidates = DataWarehouseSavedQuery.objects.filter(team_id=team_id, created_by_id=user_id)
    if ids is not None:
        valid_ids = [UUID(value) for value in ids if UUIDT.is_valid_uuid(value)]
        if not valid_ids:
            return frozenset()
        candidates = candidates.filter(id__in=valid_ids)
    return frozenset(candidates.values_list("id", flat=True))


def allowed_saved_query_ids(
    team_id: int,
    user_access_control: "UserAccessControl",
    *,
    required_level: "AccessControlLevel" = "viewer",
    ids: Collection[UUID] | None = None,
) -> frozenset[UUID]:
    """The saved queries this caller may reach at ``required_level``.

    ``ids`` narrows the objects loaded before their access controls are read, so a caller asking
    about one view does not pay for the whole project. ``None`` asks about every view; an empty
    collection asks about none.
    """
    if ids is not None and not ids:
        return frozenset()
    if ids is None:
        return user_access_control.allowed_object_ids(
            "warehouse_view",
            team_id,
            required_level,
            lambda: _resolve_allowed_saved_query_ids(team_id, user_access_control, required_level, None),
        )
    return _resolve_allowed_saved_query_ids(team_id, user_access_control, required_level, ids)


def allowed_saved_query_ids_for(
    team_id: int, subject: Subject | None, *, action: Action = Action.VIEW, ids: Collection[UUID] | None = None
) -> frozenset[UUID]:
    """The saved queries ``subject`` may take ``action`` on, checked through the authorization SDK.

    ``ids`` narrows the views checked. ``None`` checks every view; an empty collection checks none.
    """
    if ids is not None and not ids:
        return frozenset()
    candidates = DataWarehouseSavedQuery.objects.filter(team_id=team_id).exclude(deleted=True)
    if ids is not None:
        candidates = candidates.filter(id__in=ids)
    rows = list(candidates.values_list("id", "created_by_id"))
    allowed = authorization.check(
        [
            CheckRequest(
                resource=Resource(
                    type=ResourceType.WAREHOUSE_VIEW,
                    id=str(saved_query_id),
                    project_id=team_id,
                    created_by_id=created_by_id,
                ),
                action=action,
                subject=subject,
            )
            for saved_query_id, created_by_id in rows
        ]
    )
    return frozenset(row[0] for row, ok in zip(rows, allowed, strict=True) if ok)


def _resolve_allowed_saved_query_ids(
    team_id: int,
    user_access_control: "UserAccessControl",
    required_level: "AccessControlLevel",
    ids: Collection[UUID] | None,
) -> frozenset[UUID]:
    candidates = DataWarehouseSavedQuery.objects.filter(team_id=team_id).exclude(deleted=True)
    if ids is not None:
        candidates = candidates.filter(id__in=ids)
    saved_queries = list(candidates.only("id", "created_by_id"))
    user_access_control.preload_object_access_controls(list(saved_queries))
    return frozenset(
        saved_query.id
        for saved_query in saved_queries
        if user_access_control.check_access_level_for_object(saved_query, required_level)
    )


def backing_table_ids_by_saved_query(team_id: int, *, table_ids: Collection[UUID] | None = None) -> dict[UUID, UUID]:
    """Private backing table ids mapped to their saved query ids. One query.

    Includes soft-deleted saved queries because deleting a view leaves its backing table behind.
    The URL predicate deliberately matches the HogQL catalog's private-backing-table exclusion.

    ``table_ids`` narrows the lookup to the tables a caller asked about, so a caller holding a
    handful of tables does not load the team's whole view list. ``None`` asks about every table; an
    empty collection asks about none.
    """
    if table_ids is not None and not table_ids:
        return {}
    saved_queries = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, table__isnull=False)
        .select_related("table")
        .only("id", "team_id", "table_id", "table__url_pattern")
    )
    if table_ids is not None:
        saved_queries = saved_queries.filter(table_id__in=table_ids)
    return {
        saved_query.table_id: saved_query.id
        for saved_query in saved_queries
        if saved_query.table_id is not None
        and saved_query.table is not None
        and saved_query.folder_path in saved_query.table.url_pattern
    }


def table_backs_endpoint_view(team_id: int, table_id: UUID) -> bool:
    """Whether a live endpoint view keeps its materialized rows in this table."""
    return (
        DataWarehouseSavedQuery.objects.filter(
            team_id=team_id, table_id=table_id, origin=DataWarehouseSavedQuery.Origin.ENDPOINT
        )
        .exclude(deleted=True)
        .exists()
    )


def get_materialized_table_uri(team_id: int, saved_query_id: UUID | str) -> str | None:
    """The S3 Delta table a materialized view's rows live in, for a consumer that reads them directly.

    None when the view no longer resolves or was never materialized — either way there is no Delta
    table to read. The path is built from the same two model properties the materialization activity
    writes to (``_build_model_table_uri``), so a reader lands on the table that run produced.
    """
    saved_query = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id=saved_query_id)
        .exclude(deleted=True)
        .select_related("table")
        .first()
    )
    if saved_query is None or not saved_query.is_materialized:
        return None
    return f"{settings.BUCKET_URL}/{saved_query.folder_path}/{saved_query.storage_name}"


def get_node_ids_for_saved_queries(team_id: int, saved_query_ids: Iterable[UUID | str]) -> dict[str, str]:
    """The DAG node each of these saved queries sits on, as one query.

    A saved query can appear in several DAGs; the lowest node id wins so a link built from this
    stays put across refreshes instead of following whichever row the database returned first.
    """
    ids = list(saved_query_ids)
    if not ids:
        return {}
    rows = (
        Node.objects.filter(team_id=team_id, saved_query_id__in=ids).order_by("id").values_list("saved_query_id", "id")
    )
    nodes: dict[str, str] = {}
    for saved_query_id, node_id in rows:
        nodes.setdefault(str(saved_query_id), str(node_id))
    return nodes


def get_node_ids_for_posthog_tables(team_id: int, table_names: Iterable[str]) -> dict[str, str]:
    """The DAG node each of these PostHog tables sits on, as one query. A table no view reads has none."""
    names = list(table_names)
    if not names:
        return {}
    rows = (
        Node.objects.filter(
            team_id=team_id,
            type=NodeType.TABLE,
            name__in=names,
            saved_query__isnull=True,
            properties__origin=POSTHOG_TABLE_ORIGIN,
        )
        .order_by("id")
        .values_list("name", "id")
    )
    nodes: dict[str, str] = {}
    for name, node_id in rows:
        nodes.setdefault(name, str(node_id))
    return nodes


def get_saved_query_ids_for_nodes(team_id: int, node_ids: Iterable[UUID | str]) -> list[str]:
    """The saved queries behind these DAG nodes. Source-table nodes have none and are dropped."""
    rows = Node.objects.filter(team_id=team_id, id__in=list(node_ids), saved_query__isnull=False).values_list(
        "saved_query_id", flat=True
    )
    return [str(saved_query_id) for saved_query_id in rows]


def dependent_saved_query_ids(team_id: int, saved_query_ids: Collection[UUID]) -> dict[UUID, frozenset[UUID]]:
    """The live saved queries that read directly from each given one, keyed by the given id.

    Follows the edges of every node a saved query has, so a dependent in another DAG counts too.
    """
    dependents: dict[UUID, set[UUID]] = {saved_query_id: set() for saved_query_id in saved_query_ids}
    edges = (
        Edge.objects.filter(
            team_id=team_id,
            source__saved_query_id__in=saved_query_ids,
            target__saved_query__isnull=False,
        )
        .exclude(target__saved_query__deleted=True)
        .values_list("source__saved_query_id", "target__saved_query_id")
    )
    for source_id, target_id in edges:
        dependents[source_id].add(target_id)
    return {saved_query_id: frozenset(ids) for saved_query_id, ids in dependents.items()}


def saved_query_ids_upstream_first(team_id: int, saved_query_ids: Collection[UUID]) -> list[UUID]:
    """Order saved query ids so every upstream view precedes its downstream views."""
    view_ids = set(saved_query_ids)
    sorter: TopologicalSorter[UUID] = TopologicalSorter({view_id: set() for view_id in sorted(view_ids)})
    for source_id, target_ids in dependent_saved_query_ids(team_id, view_ids).items():
        for target_id in target_ids & view_ids:
            sorter.add(target_id, source_id)
    return list(sorter.static_order())


def saved_query_node_ids(team_id: int, saved_query_id: UUID | str) -> set[str]:
    """The DAG nodes that stand for this saved query."""
    return _node_ids_standing_for(team_id, {str(saved_query_id)})


def _node_ids_standing_for(team_id: int, saved_query_ids: set[str]) -> set[str]:
    return {
        str(node_id)
        for node_id in Node.objects.filter(team_id=team_id, saved_query_id__in=saved_query_ids).values_list(
            "id", flat=True
        )
    }


def reachable_node_ids(team_id: int, start_node_ids: set[str], *, upstream: bool, max_depth: int | None) -> set[str]:
    """Node ids reachable from `start_node_ids` within `max_depth` hops, the start nodes excluded.

    One query per hop, each reading the frontier's edges off the `Edge` foreign-key indexes, so
    the work is bounded by the cone that is reached rather than by every edge the team owns.
    Upstream follows edges into the frontier back to their sources; downstream follows edges
    out of it to their targets.
    """
    edges = Edge.objects.filter(team_id=team_id)

    reached: set[str] = set()
    frontier = set(start_node_ids)
    depth = 0
    while frontier and (max_depth is None or depth < max_depth):
        if upstream:
            neighbor_ids = edges.filter(target_id__in=frontier).values_list("source_id", flat=True)
        else:
            neighbor_ids = edges.filter(source_id__in=frontier).values_list("target_id", flat=True)
        frontier = {str(neighbor_id) for neighbor_id in neighbor_ids} - reached - start_node_ids
        reached |= frontier
        depth += 1
    return reached


def upstream_table_refs(team_id: int, saved_query_id: UUID | str) -> frozenset[UpstreamTableRef]:
    """The tables this saved query reads from, directly or through other views in any DAG."""
    return frozenset(
        UpstreamTableRef(
            name=name,
            warehouse_table_id=_warehouse_table_id(properties),
            is_posthog_table=properties.get("origin") == POSTHOG_TABLE_ORIGIN,
        )
        for name, properties in _upstream_table_nodes(team_id, str(saved_query_id))
    )


def _upstream_table_nodes(team_id: int, saved_query_id: str) -> list[tuple[str, dict[str, object]]]:
    start_node_ids = _node_ids_standing_for(team_id, {saved_query_id})
    reached = reachable_node_ids(team_id, start_node_ids, upstream=True, max_depth=None)
    return [
        (name, properties or {})
        for name, properties in Node.objects.filter(team_id=team_id, id__in=reached, type=NodeType.TABLE).values_list(
            "name", "properties"
        )
    ]


def _warehouse_table_id(properties: dict[str, object]) -> str | None:
    warehouse_table_id = properties.get(WAREHOUSE_TABLE_ID_PROPERTY)
    return str(warehouse_table_id) if warehouse_table_id else None


def upstream_saved_query_ids(team_id: int, saved_query_id: UUID | str) -> frozenset[UUID]:
    """The saved queries this saved query reads from, directly or through other views in any DAG."""
    start_node_ids = _node_ids_standing_for(team_id, {str(saved_query_id)})
    reached = reachable_node_ids(team_id, start_node_ids, upstream=True, max_depth=None)
    return frozenset(
        Node.objects.filter(team_id=team_id, id__in=reached, saved_query_id__isnull=False)
        .exclude(saved_query_id=saved_query_id)
        .values_list("saved_query_id", flat=True)
    )


def saved_query_ids_built_on_connection(team_id: int, connection_id: UUID | str) -> frozenset[UUID]:
    """The live saved queries whose built table is on this connection."""
    return frozenset(
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, table__external_data_source_id=connection_id)
        .exclude(deleted=True)
        .values_list("id", flat=True)
    )


def downstream_saved_query_ids(team_id: int, saved_query_id: UUID | str) -> frozenset[UUID]:
    """The saved queries that read from this one, directly or through other views in any DAG."""
    start_node_ids = _node_ids_standing_for(team_id, {str(saved_query_id)})
    reached = reachable_node_ids(team_id, start_node_ids, upstream=False, max_depth=None)
    return frozenset(
        Node.objects.filter(team_id=team_id, id__in=reached, saved_query_id__isnull=False)
        .exclude(saved_query_id=saved_query_id)
        .values_list("saved_query_id", flat=True)
    )


def unbuilt_upstream_saved_query_ids(
    team_id: int, saved_query_id: UUID | str, *, engine: DataModelingJobEngine
) -> frozenset[UUID]:
    """The upstream saved queries of this one that have never completed a build on ``engine``."""
    upstream_ids = upstream_saved_query_ids(team_id, saved_query_id)
    built_ids = DataModelingJob.objects.filter(
        team_id=team_id,
        saved_query_id__in=upstream_ids,
        engine=engine,
        status=DataModelingJobStatus.COMPLETED,
    ).values_list("saved_query_id", flat=True)
    return upstream_ids - frozenset(built_ids)


def last_query_change_at(team_id: int, saved_query_ids: Collection[UUID]) -> datetime | None:
    """When someone last changed the query of any of these saved queries, per the activity log."""
    return ActivityLog.objects.filter(
        team_id=team_id,
        scope=SAVED_QUERY_ACTIVITY_SCOPE,
        item_id__in=[str(saved_query_id) for saved_query_id in saved_query_ids],
        activity=UPDATED_ACTIVITY,
        detail__changes__contains=[{"field": QUERY_FIELD}],
    ).aggregate(changed_at=Max("created_at"))["changed_at"]


def completed_full_refresh_workflow_ids(team_id: int, saved_query_id: UUID | str, *, since: datetime) -> frozenset[str]:
    """The workflow ids of this saved query's ClickHouse full refreshes that completed and started at or after ``since``."""
    workflow_ids = DataModelingJob.objects.filter(
        team_id=team_id,
        saved_query_id=saved_query_id,
        engine=DataModelingJobEngine.CLICKHOUSE,
        status=DataModelingJobStatus.COMPLETED,
        run_mode=DataModelingJobRunMode.FULL_REFRESH,
        created_at__gte=since,
    ).values_list("workflow_id", flat=True)
    return frozenset(workflow_id for workflow_id in workflow_ids if workflow_id is not None)
