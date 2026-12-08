"""Dry-run the materialization rules for a project's saved queries, so staff can tell a customer which of
their views can be materialized, and which incrementally, without acting as the customer.

Reads only. It runs the same rule functions as the materialize and incremental-config writes, but never
calls `schedule_materialization` or saves a row.
"""

import dataclasses
from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID

from posthog.hogql.database.database import Database

from posthog.exceptions_capture import capture_exception
from posthog.paging import Page, PageRequest
from posthog.queryset_paging import select_page

from products.data_modeling.backend.facade.contracts import (
    EligibilityResult,
    IncrementalConfig,
    ModeEligibility,
    ViewMaterializationEligibility,
)
from products.data_modeling.backend.logic.freshness import humanize_cadence, intersect_target_bounds
from products.data_modeling.backend.logic.incremental import parse_incremental_config
from products.data_modeling.backend.logic.incremental_eligibility import (
    check_incremental_eligibility,
    definition_database,
    propose_incremental_config,
    query_parses_but_does_not_resolve,
)
from products.data_modeling.backend.logic.node_frequency import FrequencyGraph, build_frequency_graph
from products.data_modeling.backend.logic.saved_query_materialization import MANAGED_VIEWSET_REFUSAL
from products.data_modeling.backend.logic.saved_query_reads import clickhouse_column_types
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.node import Node

NO_DAG_NODE_UNCHECKED = "Cadence limits: the view has no node in the project's DAG, so its lineage is unknown."
NO_CADENCE_BLOCKER = "No refresh cadence fits this view's lineage. An upstream source or view limits it."
NO_KEY_CANDIDATE_BLOCKER = "No output column can serve as the incremental key. It needs a date, time or number column."
NO_CONFIG_UNCHECKED = "Key checks: the view has no incremental key and unique key yet."
NO_COLUMN_TYPES_UNCHECKED = "Nullable unique key: the view has no stored column types until its first run."
INCREMENTAL_CHECK_FAILED_UNCHECKED = (
    "Incremental checks: the check failed with an error. The error went to error tracking."
)
STANDARD_CHECK_FAILED_UNCHECKED = "Cadence limits: the check failed with an error. The error went to error tracking."
QUERY_UNRESOLVED_UNCHECKED = (
    "Incremental checks: the query does not match the project's tables, so its output columns are unknown."
)


class _SchemaUnavailable(Exception):
    """The team's HogQL schema failed to build. The build error already went to error tracking."""


class _TeamDatabase:
    """The team's HogQL schema, built at most once per page, and only when a view needs it.

    A failed build is not retried, so a broken schema is built and reported once per page, not once per view.
    """

    def __init__(self, team_id: int) -> None:
        self._team_id = team_id
        self._database: Database | None = None
        self._failed = False

    def get(self) -> Database:
        if self._failed:
            raise _SchemaUnavailable
        if self._database is None:
            try:
                # No user: staff read the definitions as the system does, without the customer's warehouse access rules.
                self._database = definition_database(self._team_id)
            except Exception as error:
                self._failed = True
                capture_exception(error, {"team_id": self._team_id})
                raise _SchemaUnavailable from error
        return self._database


class _LineageUnavailable(Exception):
    """A DAG's frequency graph failed to build. The build error already went to error tracking."""


class _PageLineage:
    """The DAG nodes of a page's views, with each DAG's frequency graph built at most once per page.

    A failed build is not retried, so a broken DAG is built and reported once per page, not once per view.
    """

    def __init__(self, team_id: int, saved_query_ids: Sequence[UUID]) -> None:
        self._nodes: dict[UUID, list[Node]] = {}
        for node in Node.objects.filter(team_id=team_id, saved_query_id__in=saved_query_ids).select_related("dag"):
            if node.saved_query_id is not None:
                self._nodes.setdefault(node.saved_query_id, []).append(node)
        self._graphs: dict[str, FrequencyGraph | None] = {}

    def allowed_cadences(self, saved_query_id: UUID) -> tuple[timedelta, ...] | None:
        """The cadences `saved_query_target_bounds` allows, without its freshness previews. None when no node holds the view."""
        nodes = self._nodes.get(saved_query_id)
        if not nodes:
            return None
        per_dag = []
        for node in nodes:
            per_dag.append(self._graph(node).target_bounds(str(node.id)))
        return intersect_target_bounds(per_dag).allowed

    def _graph(self, node: Node) -> FrequencyGraph:
        dag_key = str(node.dag_id)
        if dag_key not in self._graphs:
            try:
                self._graphs[dag_key] = build_frequency_graph(node.dag)
            except Exception as error:
                self._graphs[dag_key] = None
                capture_exception(error, {"team_id": node.team_id, "dag_id": dag_key})
                raise _LineageUnavailable from error
        graph = self._graphs[dag_key]
        if graph is None:
            raise _LineageUnavailable
        return graph


def diagnose_materialization_eligibility(
    team_id: int, page: PageRequest, saved_query_ids: Sequence[UUID] = ()
) -> Page[ViewMaterializationEligibility]:
    """The live saved queries of a team, by name, each with its standard and incremental eligibility.

    Restricted to `saved_query_ids` when any are given. An ID of another team or of a deleted view matches nothing.
    """
    views = DataWarehouseSavedQuery.objects.filter(team_id=team_id).exclude(deleted=True)
    if saved_query_ids:
        views = views.filter(id__in=saved_query_ids)
    rows = select_page(views.order_by("name"), page)
    database = _TeamDatabase(team_id)
    lineage = _PageLineage(team_id, [view.id for view in rows.results])
    return rows.map(lambda view: _diagnose(view, database, lineage))


def missing_saved_query_ids(team_id: int, saved_query_ids: Sequence[UUID]) -> tuple[UUID, ...]:
    """The IDs that name no live saved query of this team, in the order given."""
    live = set(
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, id__in=saved_query_ids)
        .exclude(deleted=True)
        .values_list("id", flat=True)
    )
    return tuple(saved_query_id for saved_query_id in saved_query_ids if saved_query_id not in live)


def _diagnose(
    view: DataWarehouseSavedQuery, database: _TeamDatabase, lineage: _PageLineage
) -> ViewMaterializationEligibility:
    config = parse_incremental_config(view.incremental_config)
    try:
        standard = _standard(view, lineage)
    except _LineageUnavailable:
        standard = ModeEligibility(unchecked=(STANDARD_CHECK_FAILED_UNCHECKED,))
    except Exception as error:
        capture_exception(error, {"team_id": view.team_id, "saved_query_id": str(view.id)})
        standard = ModeEligibility(unchecked=(STANDARD_CHECK_FAILED_UNCHECKED,))
    return ViewMaterializationEligibility(
        saved_query_id=view.id,
        name=view.name,
        is_materialized=bool(view.is_materialized),
        has_incremental_config=config is not None,
        standard=standard,
        incremental=_incremental(view, config, standard, database),
    )


def _view_blockers(view: DataWarehouseSavedQuery) -> tuple[str, ...]:
    """The refusals of `_enable_materialization` and the materialize action that depend only on the view."""
    if view.managed_viewset_id is not None:
        return (MANAGED_VIEWSET_REFUSAL,)
    materialize = view.engine.can_materialize
    if not materialize.available:
        assert materialize.reason is not None
        return (materialize.reason,)
    return ()


def _standard(view: DataWarehouseSavedQuery, lineage: _PageLineage) -> ModeEligibility:
    blockers = _view_blockers(view)
    if blockers:
        return ModeEligibility(blockers=blockers)
    allowed = lineage.allowed_cadences(view.id)
    if allowed is None:
        return ModeEligibility(unchecked=(NO_DAG_NODE_UNCHECKED,))
    if not allowed:
        return ModeEligibility(blockers=(NO_CADENCE_BLOCKER,))
    fastest, slowest = humanize_cadence(allowed[0]), humanize_cadence(allowed[-1])
    cadences = f"every {fastest}" if fastest == slowest else f"from every {fastest} to every {slowest}"
    if view.is_materialized:
        return ModeEligibility(next_step=f"It is materialized. It can refresh {cadences}.")
    return ModeEligibility(next_step=f"Materialize it. It can refresh {cadences}.")


def _incremental(
    view: DataWarehouseSavedQuery,
    config: IncrementalConfig | None,
    standard: ModeEligibility,
    database: _TeamDatabase,
) -> ModeEligibility:
    view_blockers = _view_blockers(view)
    if view_blockers:
        return ModeEligibility(blockers=view_blockers)
    if standard.blockers:
        return ModeEligibility(blockers=("Incremental refresh needs materialization, which this view cannot use.",))
    try:
        incremental = _incremental_rules(view, config, database)
    except _SchemaUnavailable:
        incremental = ModeEligibility(unchecked=(INCREMENTAL_CHECK_FAILED_UNCHECKED,))
    except Exception as error:
        capture_exception(error, {"team_id": view.team_id, "saved_query_id": str(view.id)})
        incremental = ModeEligibility(unchecked=(INCREMENTAL_CHECK_FAILED_UNCHECKED,))
    # Incremental refresh runs on materialization, so a materialization rule that could not run is unchecked here too.
    return dataclasses.replace(incremental, unchecked=(*standard.unchecked, *incremental.unchecked))


def _incremental_rules(
    view: DataWarehouseSavedQuery, config: IncrementalConfig | None, database: _TeamDatabase
) -> ModeEligibility:
    column_types = clickhouse_column_types(view.columns)
    sql = (view.query or {}).get("query") or ""
    schema = database.get()
    result = check_incremental_eligibility(sql, config, column_types=column_types or None, database=schema)
    blockers = tuple(result.blockers)
    warnings = tuple(result.warnings)
    if query_parses_but_does_not_resolve(sql, schema):
        # The checks above fell back to the unresolved query, so neither a pass nor a blocker from them holds.
        return ModeEligibility(
            warnings=warnings,
            unchecked=(QUERY_UNRESOLVED_UNCHECKED,),
            next_step="Fix the query so it runs against the project's tables, then check again.",
        )

    if config is not None:
        unchecked = () if column_types else (NO_COLUMN_TYPES_UNCHECKED,)
        if blockers:
            next_step = "Change the incremental key or unique key, or the query, to clear the blockers."
        elif view.is_materialized:
            next_step = "Incremental refresh is set up."
        else:
            next_step = "Materialize the view to start incremental refresh with its keys."
        return ModeEligibility(blockers=blockers, warnings=warnings, unchecked=unchecked, next_step=next_step)

    if not blockers and not result.key_candidates:
        blockers = (NO_KEY_CANDIDATE_BLOCKER,)
    if blockers:
        return ModeEligibility(blockers=blockers, warnings=warnings)
    return ModeEligibility(
        warnings=warnings,
        unchecked=(NO_CONFIG_UNCHECKED,),
        next_step=_key_suggestion(sql, column_types, result, database),
    )


def _key_suggestion(sql: str, column_types: dict[str, str], result: EligibilityResult, database: _TeamDatabase) -> str:
    proposal = propose_incremental_config(sql, column_types, database=database.get())
    if proposal is not None:
        return (
            f"Set incremental key {proposal.incremental_key} and unique key {', '.join(proposal.unique_key)}. "
            "These keys pass every check."
        )
    return (
        f"Pick an incremental key from {', '.join(result.key_candidates)}, and a unique key that identifies each row."
    )
