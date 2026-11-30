from uuid import UUID

from django.db import transaction
from django.db.models import Exists, OuterRef

from posthog.hogql.database.database import Database

from posthog.dataclasses import frozen
from posthog.models import Team

from products.data_modeling.backend.facade.contracts import LineageResyncLine, LineageResyncOutcome, TeamLineageResync
from products.data_modeling.backend.logic.node_suspension import suspension_state
from products.data_modeling.backend.logic.saved_query_dag_sync import lineage_database, sync_saved_query_to_dag
from products.data_modeling.backend.logic.schedule_reconcile import maybe_reconcile_dag
from products.data_modeling.backend.models.dag import DAG
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.edge import Edge
from products.data_modeling.backend.models.node import Node


@frozen
class _LineageState:
    parents: frozenset[tuple[UUID, str]]
    node_types: frozenset[str]


@frozen
class _LineageChange:
    added: frozenset[str]
    removed: frozenset[str]
    node_types_before: frozenset[str]
    node_types_after: frozenset[str]

    @property
    def is_empty(self) -> bool:
        return not self.added and not self.removed and self.node_types_before == self.node_types_after

    def describe(self) -> str:
        parts = [f"+{name}" for name in sorted(self.added)] + [f"-{name}" for name in sorted(self.removed)]
        if self.node_types_before != self.node_types_after:
            parts.append(f"type {sorted(self.node_types_before)} -> {sorted(self.node_types_after)}")
        return ", ".join(parts) or "parent replaced under the same name"


def teams_with_saved_query_nodes(team_ids: list[int] | None, resume_after_team_id: int | None) -> list[int]:
    teams = Team.objects.filter(Exists(Node.objects.filter(team_id=OuterRef("pk"), saved_query__isnull=False)))
    if team_ids:
        teams = teams.filter(id__in=team_ids)
    if resume_after_team_id is not None:
        teams = teams.filter(id__gt=resume_after_team_id)
    return list(teams.order_by("id").values_list("id", flat=True))


def resync_team_lineage(team_id: int, *, apply: bool) -> TeamLineageResync:
    try:
        team = Team.objects.get(pk=team_id)
        database = lineage_database(team)
        saved_queries = _saved_queries_with_nodes(team_id)
    except Exception as error:
        return TeamLineageResync(team_id=team_id, checked=0, lines=(), load_error=repr(error))

    lines = tuple(line for saved_query in saved_queries if (line := _resync_line(saved_query, database, apply)))
    if apply and any(line.outcome == LineageResyncOutcome.CHANGED for line in lines):
        maybe_reconcile_dag(DAG.get_or_create_default(team))
    return TeamLineageResync(team_id=team_id, checked=len(saved_queries), lines=lines)


def _saved_queries_with_nodes(team_id: int) -> list[DataWarehouseSavedQuery]:
    saved_queries = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id, managed_viewset__isnull=True)
        .exclude(deleted=True)
        .filter(Exists(Node.objects.filter(saved_query_id=OuterRef("pk"))))
        .select_related("team")
        .order_by("created_at")
    )
    return [saved_query for saved_query in saved_queries if saved_query.engine.has_lineage.available]


def _resync_line(saved_query: DataWarehouseSavedQuery, database: Database, apply: bool) -> LineageResyncLine | None:
    if _is_suspended(saved_query):
        return _line(saved_query, LineageResyncOutcome.SKIPPED_SUSPENDED, "suspended")
    try:
        change = _resync(saved_query, database, apply=apply)
    except Exception as error:
        return _line(saved_query, LineageResyncOutcome.FAILED, repr(error))
    if change.is_empty:
        return None
    return _line(saved_query, LineageResyncOutcome.CHANGED, change.describe())


def _line(saved_query: DataWarehouseSavedQuery, outcome: LineageResyncOutcome, detail: str) -> LineageResyncLine:
    return LineageResyncLine(
        saved_query_id=saved_query.id, saved_query_name=saved_query.name, outcome=outcome, detail=detail
    )


def _is_suspended(saved_query: DataWarehouseSavedQuery) -> bool:
    return any(suspension_state(node) for node in Node.objects.filter(saved_query=saved_query))


def _lineage_state(saved_query: DataWarehouseSavedQuery) -> _LineageState:
    parents = Edge.objects.filter(target__saved_query=saved_query).values_list("source_id", "source__name")
    node_types = Node.objects.filter(saved_query=saved_query).values_list("type", flat=True)
    return _LineageState(parents=frozenset(parents), node_types=frozenset(node_types))


def _resync(saved_query: DataWarehouseSavedQuery, database: Database, *, apply: bool) -> _LineageChange:
    before = _lineage_state(saved_query)
    with transaction.atomic():
        sync_saved_query_to_dag(saved_query, reconcile=False, database=database)
        after = _lineage_state(saved_query)
        if not apply:
            transaction.set_rollback(True)
    return _LineageChange(
        added=frozenset(name for _, name in after.parents - before.parents),
        removed=frozenset(name for _, name in before.parents - after.parents),
        node_types_before=before.node_types,
        node_types_after=after.node_types,
    )
