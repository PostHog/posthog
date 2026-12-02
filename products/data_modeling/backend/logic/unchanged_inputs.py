"""Decide whether a scheduled build of a materialized model can be skipped because nothing it reads changed.

A build records an `InputSnapshot` before it reads anything: a fingerprint of the compiled query, and
one version token for each table the query reads. The next scheduled run takes a new snapshot and
skips the build when both match the recorded one.

Only two kinds of table have a version token. A synced import has one that moves when a sync
publishes data. Another materialized model has one that moves when a run of that model ends. A model
that reads any other table (events, persons, a self-managed table, a table function) always builds.
So does a model that calls a function whose value depends on when the query runs.

The snapshot is taken before the read. A change that lands while the build runs moves a token past
the recorded one, so the next run builds again. An import publishes its files before it stamps
`last_synced_at`, which gives its token the same property.
"""

import re
import json
import hashlib
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import OuterRef, Subquery

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import Table
from posthog.hogql.database.s3_table import S3Table
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.functions.prompt_jev import PromptJevFinder
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.printer import prepare_ast_for_printing, print_prepared_ast
from posthog.hogql.visitor import TraversingVisitor

from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.ph_client import feature_enabled_or_false

from products.data_modeling.backend.facade.system_tables import DATA_MODELING_ALLOWED_SYSTEM_TABLES
from products.data_modeling.backend.logic.incremental import get_incremental_config
from products.data_modeling.backend.logic.incremental_filter import WINDOW_START_PLACEHOLDER, parse_model_query
from products.data_modeling.backend.logic.incremental_plan import resolve_write_plan
from products.data_modeling.backend.models import DataModelingJob, DataModelingJobEngine, DataModelingJobStatus
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.edge import Edge
from products.data_modeling.backend.models.modeling import bounded_resolver_factory_for_view
from products.data_modeling.backend.models.node import Node, NodeType
from products.warehouse_sources.backend.facade.api import published_data_versions

SKIP_UNCHANGED_BUILDS_FLAG = "data-modeling-skip-unchanged-builds"

# A bound on how long a missed invalidation can keep a table stale. The snapshot covers what the
# query reads and how it compiles, and anything it does not cover is rebuilt at this age.
MAX_SNAPSHOT_AGE = timedelta(days=7)

_SNAPSHOT_VERSION = 1
_SYSTEM_KEY = "system"
_SKIP_UNCHANGED_BUILDS_KEY = "skip_unchanged_builds"
_WAREHOUSE_ORIGIN = "warehouse"

# ClickHouse functions whose result changes between two runs over the same data: the clock, random
# values, and state outside the tables the query reads. Matched against the printed SQL, because
# several HogQL names print to one of these and the printer adds some itself. Printed SQL holds
# every string constant as a parameter, so a name here can only be a call.
_VOLATILE_CALL = re.compile(
    r"\b("
    r"now\w*|today|yesterday|curdate|current_\w+|utc_?timestamp"
    r"|rand\w*|canonicalrand|fuzzbits|generate\w+"
    r"|dict(?:get|has)\w*|joinget\w*|getsetting|getmacro"
    r"|hostname|fqdn|uptime|version|query_?id|sleep\w*"
    r")\s*\(",
    re.IGNORECASE,
)


DATE_PARSING_WARNING = (
    "This model reads dates from text. A date with no year takes its year from the day the model is built, "
    "so the result can change when no source has changed."
)
_BEST_EFFORT_DATE_PARSER = re.compile(r"\bparseDateTime(?:64)?BestEffort\w*\(\s*(?:%\((\w+)\)s)?", re.IGNORECASE)
_FOUR_DIGIT_YEAR = re.compile(r"\d{4}")


@frozen
class InputSnapshot:
    """What a model's query reads, as it was before a run read it."""

    definition: str
    sources: Mapping[str, str]
    captured_at: datetime
    # Ways the model can change that the snapshot does not see. They do not stop a skip, and they
    # are not stored: they describe the query, and a new snapshot states them again.
    warnings: tuple[str, ...] = ()

    def to_stored(self) -> dict[str, object]:
        return {
            "version": _SNAPSHOT_VERSION,
            "definition": self.definition,
            "sources": dict(self.sources),
            "captured_at": self.captured_at.isoformat(),
        }

    @classmethod
    def from_stored(cls, stored: object) -> "InputSnapshot | None":
        """None for a value this code did not write, which the caller treats as no recorded inputs."""
        if not isinstance(stored, dict) or stored.get("version") != _SNAPSHOT_VERSION:
            return None
        definition, sources, captured_at = stored.get("definition"), stored.get("sources"), stored.get("captured_at")
        if not isinstance(definition, str) or not isinstance(sources, dict) or not isinstance(captured_at, str):
            return None
        try:
            return cls(
                definition=definition,
                sources={str(key): str(token) for key, token in sources.items()},
                captured_at=datetime.fromisoformat(captured_at),
            )
        except ValueError:
            return None


@frozen
class Ineligible:
    """The model can change without any tracked input changing, so every run builds it."""

    reason: str


@frozen
class LastRun:
    """The latest ClickHouse run of the model that was not blocked by an upstream model."""

    job_id: UUID
    completed: bool
    snapshot: InputSnapshot | None


class BuildReason(StrEnum):
    INELIGIBLE = "ineligible"
    NO_PREVIOUS_RUN = "no_previous_run"
    LAST_RUN_NOT_COMPLETED = "last_run_not_completed"
    NO_RECORDED_INPUTS = "no_recorded_inputs"
    DEFINITION_CHANGED = "definition_changed"
    SOURCE_CHANGED = "source_changed"
    SNAPSHOT_TOO_OLD = "snapshot_too_old"
    FEEDS_A_ROW_CONSUMER = "feeds_a_row_consumer"
    CHECK_FAILED = "check_failed"
    CHECK_OVERRAN = "check_overran"
    OUTPUT_MISSING = "output_missing"
    ANOTHER_RUN_STARTED = "another_run_started"


@frozen
class Verdict:
    """Why the model must build. With no reason, the build can be skipped."""

    build_reason: BuildReason | None = None
    detail: str = ""

    @property
    def skip(self) -> bool:
        return self.build_reason is None


def decide(*, current: InputSnapshot | Ineligible, last_run: LastRun | None) -> Verdict:
    if isinstance(current, Ineligible):
        return Verdict(build_reason=BuildReason.INELIGIBLE, detail=current.reason)
    if last_run is None:
        return Verdict(build_reason=BuildReason.NO_PREVIOUS_RUN)
    if not last_run.completed:
        return Verdict(build_reason=BuildReason.LAST_RUN_NOT_COMPLETED)
    recorded = last_run.snapshot
    if recorded is None:
        return Verdict(build_reason=BuildReason.NO_RECORDED_INPUTS)
    changed = sorted(
        key
        for key in current.sources.keys() | recorded.sources.keys()
        if current.sources.get(key) != recorded.sources.get(key)
    )
    # Sources come first because a publish can also move a table's files, which changes the compiled query.
    if changed:
        return Verdict(build_reason=BuildReason.SOURCE_CHANGED, detail=", ".join(changed[:3]))
    if recorded.definition != current.definition:
        return Verdict(build_reason=BuildReason.DEFINITION_CHANGED)
    if current.captured_at - recorded.captured_at > MAX_SNAPSHOT_AGE:
        return Verdict(build_reason=BuildReason.SNAPSHOT_TOO_OLD)
    return Verdict()


def date_parsing_warning(printed_sql: str, values: Mapping[str, Any]) -> str | None:
    """A warning when the query parses a date from text that can lack a year.

    ClickHouse's best-effort parser fills in a missing year from the current date, so the same
    text can parse to another date on a later day. HogQL prints every `toDateTime` of a string as
    that parser, so a model that uses it stays eligible. A constant that names its year is exact.
    """
    for match in _BEST_EFFORT_DATE_PARSER.finditer(printed_sql):
        constant = values.get(match.group(1)) if match.group(1) else None
        if not (isinstance(constant, str) and _FOUR_DIGIT_YEAR.search(constant)):
            return DATE_PARSING_WARNING
    return None


def volatile_function(printed_sql: str) -> str | None:
    """The first function in the printed ClickHouse SQL whose value depends on when the query runs."""
    match = _VOLATILE_CALL.search(printed_sql)
    return match.group(1) if match else None


class _TableReads(TraversingVisitor):
    """Every table a prepared query reads, with the lazy joins and views it names already expanded."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[Table] = []
        self._unrecognized: list[str] = []
        self._cte_bodies_visited: set[str] = set()
        self._ctes_read: set[str] = set()

    @property
    def unrecognized(self) -> list[str]:
        """The reads this walk cannot account for, which make the model always build."""
        # A read from a CTE adds no table of its own, because the walk visits the CTE's body where
        # it is defined. A CTE whose body the walk never saw would hide the tables it reads.
        return [*self._unrecognized, *sorted(f"CTE {name}" for name in self._ctes_read - self._cte_bodies_visited)]

    def visit_cte(self, node: ast.CTE) -> None:
        self._cte_bodies_visited.add(node.name)
        super().visit_cte(node)

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        table_type = node.type
        while isinstance(table_type, ast.TableAliasType | ast.ColumnAliasedTableType):
            table_type = table_type.table_type
        if isinstance(table_type, ast.CTETableAliasType):
            table_type = table_type.cte_table_type
        if isinstance(table_type, ast.TableType | ast.LazyTableType):
            self.tables.append(table_type.table)
        elif isinstance(table_type, ast.CTETableType):
            self._ctes_read.add(table_type.name)
        elif not isinstance(node.table, ast.SelectQuery | ast.SelectSetQuery):
            self._unrecognized.append(type(node.table).__name__)
        super().visit_join_expr(node)


@frozen
class _CompiledQuery:
    printed_sql: str
    values: Mapping[str, Any]
    tables: list[Table]
    unrecognized_reads: list[str]


def _compile(team: Team, saved_query: DataWarehouseSavedQuery, sql: str) -> _CompiledQuery | Ineligible:
    """Compile the model's query the way a materialization run compiles it."""
    query = parse_model_query(sql)
    if PromptJevFinder.contains(query):
        return Ineligible(reason="asks a language model for a decision")
    modifiers = create_default_modifiers_for_team(team)
    context = HogQLContext(team=team, enable_select_queries=True, limit_top_select=False, modifiers=modifiers)
    context.database = Database.create_for(
        team=team,
        modifiers=modifiers,
        bypass_warehouse_access_control=True,
        allowed_system_tables=DATA_MODELING_ALLOWED_SYSTEM_TABLES,
    )
    settings = HogQLGlobalSettings()
    prepared = prepare_ast_for_printing(
        query,
        context=context,
        dialect="clickhouse",
        settings=settings,
        stack=[],
        resolver_factory=bounded_resolver_factory_for_view(saved_query.name),
    )
    if prepared is None:
        return Ineligible(reason="the query compiles to nothing")
    reads = _TableReads()
    reads.visit(prepared)
    printed_sql = print_prepared_ast(prepared, context, "clickhouse", stack=[], settings=settings)
    return _CompiledQuery(
        printed_sql=printed_sql, values=context.values, tables=reads.tables, unrecognized_reads=reads.unrecognized
    )


def _definition_fingerprint(
    compiled: _CompiledQuery, tables: Collection[S3Table], saved_query: DataWarehouseSavedQuery
) -> str:
    """Hash everything that decides what the query computes from the tables it reads.

    The printed SQL covers the model's own query, every view and join it expands, the columns of its
    sources, and the team settings the printer applies, such as the timezone. The printer marks
    every argument of a table's storage call as sensitive, credentials included, so those values
    stay out of the stored hash. The ones that decide which files are read are added by name.
    """
    payload = json.dumps(
        {
            "sql": compiled.printed_sql,
            "values": {key: repr(value) for key, value in compiled.values.items() if not key.endswith("_sensitive")},
            "locations": sorted(
                {(table.table_id or "", table.url, table.format, table.structure or "") for table in tables}
            ),
            "incremental": saved_query.incremental_config,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _latest_run_that_may_have_written() -> Subquery:
    """For the saved query of the outer row, the id of its latest run that could have changed its table.

    A failed or cancelled run counts, because it can end after it published. A run recorded as
    unchanged wrote nothing, and a running one is seen by the next snapshot. The subquery stops at
    the newest row that qualifies, so it reads past the model's unchanged runs since its last build
    and no further.
    """
    return Subquery(
        DataModelingJob.objects.filter(saved_query_id=OuterRef("pk"), engine=DataModelingJobEngine.CLICKHOUSE)
        .exclude(status__in=[DataModelingJobStatus.SKIPPED, DataModelingJobStatus.RUNNING])
        .exclude(run_mode=DataModelingJob.RunMode.UNCHANGED)
        .order_by("-last_run_at")
        .values("id")[:1]
    )


@frozen
class _UpstreamModel:
    saved_query_id: UUID
    latest_run_id: UUID | None


def _source_tokens(team_id: int, tables: Collection[S3Table]) -> dict[str, str] | Ineligible:
    table_ids = {table.table_id for table in tables if table.table_id}
    model_by_table_id = {
        str(table_id): _UpstreamModel(saved_query_id=saved_query_id, latest_run_id=latest_run_id)
        for saved_query_id, table_id, latest_run_id in DataWarehouseSavedQuery.objects.filter(
            team_id=team_id, table_id__in=table_ids
        )
        .exclude(deleted=True)
        .annotate(latest_run_id=_latest_run_that_may_have_written())
        .values_list("id", "table_id", "latest_run_id")
    }
    import_versions = {
        str(table_id): version
        for table_id, version in published_data_versions(team_id, [UUID(table_id) for table_id in table_ids]).items()
    }

    tokens: dict[str, str] = {}
    for table in tables:
        if not table.table_id:
            return Ineligible(reason=f"reads {table.name}, which is not a stored table")
        if table.table_id in model_by_table_id:
            model = model_by_table_id[table.table_id]
            if model.latest_run_id is None:
                return Ineligible(reason=f"reads {table.name}, which has no recorded run")
            tokens[f"model:{model.saved_query_id}"] = str(model.latest_run_id)
            continue
        version = import_versions.get(table.table_id)
        if version is None:
            return Ineligible(reason=f"reads {table.name}, which no sync reports changes for")
        tokens[f"import:{table.table_id}"] = version
    return tokens


def _query_to_compile(team: Team, saved_query: DataWarehouseSavedQuery) -> str | Ineligible:
    """The model's SQL, unless the model must build whatever its inputs are."""
    if saved_query.table_id is None:
        return Ineligible(reason="the model has no materialized table")
    sql = (saved_query.query or {}).get("query")
    if not isinstance(sql, str):
        return Ineligible(reason="the model has no SQL query")
    if WINDOW_START_PLACEHOLDER in sql:
        return Ineligible(reason="the query reads the incremental window start")
    if get_incremental_config(saved_query) is not None:
        plan = resolve_write_plan(team.pk, saved_query.id)
        if not plan.incremental:
            # The table is due a rebuild, for example after its watermark was cleared, and unchanged
            # sources do not make that rebuild unnecessary.
            return Ineligible(reason=f"the next run rebuilds the table ({plan.reason})")
    return sql


def _tracked_tables(compiled: _CompiledQuery) -> list[S3Table] | Ineligible:
    """The tables the query reads, when every one is a stored table and no function reads the clock."""
    if compiled.unrecognized_reads:
        return Ineligible(reason=f"reads from an unrecognized source ({compiled.unrecognized_reads[0]})")
    stored_tables: list[S3Table] = []
    for table in compiled.tables:
        if not isinstance(table, S3Table):
            return Ineligible(reason=f"reads {table.to_printed_hogql()}, which is not an import or a model")
        stored_tables.append(table)
    if not stored_tables:
        return Ineligible(reason="reads no table")
    volatile = volatile_function(compiled.printed_sql)
    if volatile is not None:
        return Ineligible(reason=f"calls {volatile}(), which changes between runs")
    return stored_tables


def capture_inputs(team: Team, saved_query: DataWarehouseSavedQuery, *, now: datetime) -> InputSnapshot | Ineligible:
    """Snapshot what the model reads. Call it before the run reads anything."""
    sql = _query_to_compile(team, saved_query)
    if isinstance(sql, Ineligible):
        return sql
    try:
        compiled = _compile(team, saved_query, sql)
    except BaseHogQLError as error:
        # The build that follows reports the error to the model's owner.
        return Ineligible(reason=f"the query does not compile ({type(error).__name__})")
    if isinstance(compiled, Ineligible):
        return compiled
    stored_tables = _tracked_tables(compiled)
    if isinstance(stored_tables, Ineligible):
        return stored_tables
    tokens = _source_tokens(team.pk, stored_tables)
    if isinstance(tokens, Ineligible):
        return tokens
    date_parsing = date_parsing_warning(compiled.printed_sql, compiled.values)
    return InputSnapshot(
        definition=_definition_fingerprint(compiled, stored_tables, saved_query),
        sources=tokens,
        captured_at=now,
        warnings=(date_parsing,) if date_parsing else (),
    )


def last_clickhouse_run(team_id: int, saved_query_id: UUID | str) -> LastRun | None:
    job = (
        DataModelingJob.objects.filter(
            team_id=team_id, saved_query_id=saved_query_id, engine=DataModelingJobEngine.CLICKHOUSE
        )
        # A run that an upstream failure blocked says nothing about this model's table.
        .exclude(status=DataModelingJobStatus.SKIPPED)
        .order_by("-last_run_at")
        .only("id", "status", "input_snapshot")
        .first()
    )
    if job is None:
        return None
    return LastRun(
        job_id=job.id,
        completed=job.status == DataModelingJobStatus.COMPLETED,
        snapshot=InputSnapshot.from_stored(job.input_snapshot),
    )


def skips_unchanged_builds(properties: Mapping[str, Any] | None) -> bool:
    """Whether the node opts in. Without the opt-in, every scheduled run builds the model."""
    return bool((properties or {}).get(_SYSTEM_KEY, {}).get(_SKIP_UNCHANGED_BUILDS_KEY, False))


def set_skip_unchanged_builds(node: Node, enabled: bool) -> None:
    properties = node.properties or {}
    system = properties.setdefault(_SYSTEM_KEY, {})
    if enabled:
        system[_SKIP_UNCHANGED_BUILDS_KEY] = True
    else:
        system.pop(_SKIP_UNCHANGED_BUILDS_KEY, None)
    node.properties = properties
    node.save(update_fields=["properties"])


def write_skip_unchanged_builds(team_id: int, saved_query_id: UUID, enabled: bool) -> bool:
    """Set the opt-in on every node of the saved query, and return whether any node changed.

    A saved query can have nodes in several DAGs, and a DAG run reads the opt-in from its own node.
    The rows are locked and read again, so the write keeps what a run stored in their properties
    after the caller read them. Schedule writes lock a DAG before its nodes, so a caller that also
    writes the schedule in the same transaction must do that first.
    """
    changed = False
    with transaction.atomic():
        nodes = Node.objects.select_for_update().filter(team_id=team_id, saved_query_id=saved_query_id).order_by("id")
        for node in nodes:
            if skips_unchanged_builds(node.properties) != enabled:
                set_skip_unchanged_builds(node, enabled)
                changed = True
    return changed


@frozen
class SkipEligibility:
    """Whether a scheduled run of the model can skip, as the model stands now."""

    # Why every scheduled run builds the model. None when a run can skip.
    reason: str | None
    # Ways the model can change that a skip does not see. Only a model that can skip has them.
    warnings: tuple[str, ...] = ()


def skip_eligibility(team_id: int, saved_query_id: UUID, *, now: datetime) -> SkipEligibility:
    saved_query = DataWarehouseSavedQuery.objects.select_related("team").get(team_id=team_id, id=saved_query_id)
    captured = capture_inputs(saved_query.team, saved_query, now=now)
    if isinstance(captured, Ineligible):
        return SkipEligibility(reason=captured.reason)
    return SkipEligibility(reason=None, warnings=captured.warnings)


def is_skip_unchanged_builds_enabled(team: Team) -> bool:
    return feature_enabled_or_false(
        SKIP_UNCHANGED_BUILDS_FLAG,
        str(team.uuid),
        groups={"organization": str(team.organization_id), "project": str(team.id)},
        group_properties={
            "organization": {"id": str(team.organization_id)},
            "project": {"id": str(team.id)},
        },
        # A DAG run must not wait on a request to the flags service, so a flag that cannot be
        # evaluated here reads as off, and every node builds.
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )


@frozen
class LineageEdge:
    source_id: UUID
    target_id: UUID
    source_type: NodeType
    source_origin: str | None


def nodes_reading_untracked_tables(edges: Collection[LineageEdge]) -> set[UUID]:
    """The nodes whose query reads a table that has no version token, as far as lineage shows.

    A view is expanded into the query that reads it, so what a view reads, its readers read too.
    A materialized model stops the walk, because its readers read its table and not its sources.
    """
    untracked = {
        edge.target_id
        for edge in edges
        if edge.source_type == NodeType.TABLE and edge.source_origin != _WAREHOUSE_ORIGIN
    }
    readers_of_view: dict[UUID, list[UUID]] = {}
    for edge in edges:
        if edge.source_type == NodeType.VIEW:
            readers_of_view.setdefault(edge.source_id, []).append(edge.target_id)
    pending = list(untracked)
    while pending:
        for reader in readers_of_view.get(pending.pop(), []):
            if reader not in untracked:
                untracked.add(reader)
                pending.append(reader)
    return untracked


def skip_candidate_node_ids(team: Team, dag_id: UUID | str) -> list[str]:
    """The nodes of a DAG that check their inputs before a scheduled build.

    A model is a candidate only when it opts in. The lineage filter then drops the ones the DAG
    already shows can never skip, so that their runs do not pay for a check. `capture_inputs`
    decides for the rest.
    """
    if not is_skip_unchanged_builds_enabled(team):
        return []
    # An endpoint's query is rebuilt from its version before each run, which this check does not do.
    opted_in = [
        node.id
        for node in Node.objects.filter(team_id=team.pk, dag_id=dag_id, type=NodeType.MAT_VIEW)
        .exclude(saved_query__deleted=True)
        .only("id", "properties")
        if skips_unchanged_builds(node.properties)
    ]
    if not opted_in:
        return []
    reads_untracked_table = nodes_reading_untracked_tables(
        [
            LineageEdge(
                source_id=source_id,
                target_id=target_id,
                source_type=NodeType(source_type),
                source_origin=(properties or {}).get("origin"),
            )
            for source_id, target_id, source_type, properties in Edge.objects.filter(
                team_id=team.pk, dag_id=dag_id
            ).values_list("source_id", "target_id", "source__type", "source__properties")
        ]
    )
    return [str(node_id) for node_id in opted_in if node_id not in reads_untracked_table]
