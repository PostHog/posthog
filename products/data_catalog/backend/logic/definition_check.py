"""Check a drafted metric definition against the team's data before the proposed metrics flow stores it.

A definition that names a table or a column the team does not have, or that errors when it runs, is not a metric
that a person can save and run. A definition that runs out of time or memory is valid, only heavy, so it stays.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import field
from enum import StrEnum
from typing import cast

from posthog.schema import InlineCohortCalculation

from posthog.hogql import ast
from posthog.hogql.compilation import CompilationBudget, bounded_compilation, compilation_budget
from posthog.hogql.constants import HogQLGlobalSettings, LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import LazyJoin, SavedQuery
from posthog.hogql.errors import BaseHogQLError, ImpossibleASTError, ServerConfigurationQueryError, TransientQueryError
from posthog.hogql.functions.prompt_jev import is_decision_call
from posthog.hogql.hogqlx import HOGQLX_COMPONENTS, HOGQLX_TAGS
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer import prepare_ast_for_printing
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.resolver_utils import extract_select_queries
from posthog.hogql.visitor import TraversingVisitor, clone_expr

from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.errors import QueryErrorCategory, classify_query_error
from posthog.models import Team
from posthog.sync import database_sync_to_async

from products.data_tools.backend.facade.models import DataWarehouseExpression, DataWarehouseJoin

from ..metrics import DatabaseBuildTrigger

# One team never holds more than a few ClickHouse queries at a time.
_CHECK_CONCURRENCY = 4
_CHECK_ROWS = 10
# One row can hold a large aggregate, such as `groupArray(properties)`, so the row limit does not bound the result that
# the worker buffers. An overflow throws, and the check reads it as slow, because the definition is valid.
_CHECK_RESULT_BYTES = 1024 * 1024
# The check keeps the time limit that a person's metric run in the catalog gets, so it sets no limit of its own.
# "throw" makes a timeout an error. The cluster default can return a partial result instead, which reads as a pass.
# The standard scan cap applies only to a HogQLQuery, and an aggregate or a join can use much memory before its first
# row, so the check sets its own read, memory and thread budgets. Each overflow throws, and the check reads it as slow.
_CHECK_READ_BYTES = 50 * 1024 * 1024 * 1024
_CHECK_MEMORY_BYTES = 4 * 1024 * 1024 * 1024
_CHECK_THREADS = 4
_CHECK_SETTINGS = HogQLGlobalSettings(
    timeout_overflow_mode="throw",
    max_result_bytes=_CHECK_RESULT_BYTES,
    result_overflow_mode="throw",
    max_bytes_to_read=_CHECK_READ_BYTES,
    read_overflow_mode="throw",
    max_memory_usage=_CHECK_MEMORY_BYTES,
    max_threads=_CHECK_THREADS,
)


class CheckOutcome(StrEnum):
    PASSED = "passed"
    # The definition resolved and ran, but it ran out of time or memory. It is valid, so the flow keeps it.
    SLOW = "slow"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


@frozen
class DefinitionCheck:
    outcome: CheckOutcome
    # The class name only, because an error message can quote the definition, which holds the team's SQL.
    error_type: str = ""


def check_outcome(error: Exception) -> CheckOutcome:
    """The outcome of a check that raised ``error``."""
    # These come first, because a transient error is a QueryError. None of them is a fault of the definition.
    if isinstance(error, TransientQueryError | ServerConfigurationQueryError | ImpossibleASTError):
        return CheckOutcome.INCONCLUSIVE
    # The query service classifies an internal HogQL error, such as a ResolutionError, as a system fault. Here only
    # the definition reached the resolver, so the definition is at fault.
    if isinstance(error, BaseHogQLError):
        return CheckOutcome.FAILED
    category = classify_query_error(error)
    if category == QueryErrorCategory.USER_ERROR:
        return CheckOutcome.FAILED
    if category == QueryErrorCategory.QUERY_PERFORMANCE_ERROR:
        return CheckOutcome.SLOW
    return CheckOutcome.INCONCLUSIVE


class _ModelCallFinder(TraversingVisitor):
    """Finds the functions that send text to a model: a decision call, or ``embedText``, which the printer resolves."""

    def __init__(self) -> None:
        self.found = False

    def visit_call(self, node: ast.Call) -> None:
        if is_decision_call(node.name) or node.name == "embedText":
            self.found = True
        super().visit_call(node)


class _QueryTagFinder(TraversingVisitor):
    """Finds the query tags, such as ``<TrendsQuery ... />``, the tables that the query reads, and the names in its fields.

    The resolver expands a query tag through its query runner, and a runner can read ClickHouse to build its query.
    """

    def __init__(self) -> None:
        self.found = False
        self.tables: set[str] = set()
        self.names: set[str] = set()
        self.spreads = False

    def visit_field(self, node: ast.Field) -> None:
        self.names.update(str(part) for part in node.chain)
        # A `*` puts in every saved expression of the table, without its name.
        if "*" in node.chain:
            self.spreads = True
        super().visit_field(node)

    def visit_columns_expr(self, node: ast.ColumnsExpr) -> None:
        self.spreads = True
        super().visit_columns_expr(node)

    def visit_hogqlx_tag(self, node: ast.HogQLXTag) -> None:
        if node.kind not in HOGQLX_TAGS and node.kind not in HOGQLX_COMPONENTS:
            self.found = True
        super().visit_hogqlx_tag(node)

    def visit_call(self, node: ast.Call) -> None:
        # The resolver also builds a query runner for an insight selection.
        if node.name == "matchesInsight":
            self.found = True
        super().visit_call(node)

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        if isinstance(node.table, ast.Field):
            self.tables.add(".".join(str(part) for part in node.table.chain))
        super().visit_join_expr(node)


@frozen
class QueryTagSources:
    """What the resolver puts into a query by name, besides the saved views that the query reads.

    ``expressions`` holds the bodies of the saved expressions, and ``joined_views`` the bodies of the saved views that
    a view link joins, each by the field name that a query uses.
    """

    expressions: Mapping[str, tuple[ast.Expr, ...]] = field(default_factory=dict)
    joined_views: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def query_tag_sources(team: Team, database: Database) -> QueryTagSources:
    """The team's saved expressions and view links, for the scan for query tags.

    The scan matches a name in any field, so a name that another table also uses matches too. That only fails a
    definition that would have run. The database reads only the active expressions of the default warehouse, and so
    does this read.
    """
    expressions: dict[str, list[ast.Expr]] = {}
    rows = (
        DataWarehouseExpression.objects.for_team(team.id)
        .filter(connection_id__isnull=True)
        .exclude(deleted=True)
        .values_list("field_name", "expression")
    )
    for field_name, expression in rows:
        try:
            expressions.setdefault(field_name, []).append(parse_expr(expression))
        except BaseHogQLError:
            continue
    joined_views: dict[str, list[str]] = {}
    for table_name in database.get_all_table_names():
        try:
            table = database.get_table(table_name)
        except Exception:
            continue
        for field_name, table_field in table.fields.items():
            if not isinstance(table_field, LazyJoin):
                continue
            joined = table_field.join_table
            if isinstance(joined, str):
                try:
                    joined = database.get_table(joined)
                except Exception:
                    continue
            if isinstance(joined, SavedQuery):
                joined_views.setdefault(field_name, []).append(joined.query)
    # The table list leaves out some tables that a view link can start from, such as `raw_persons`.
    links = (
        DataWarehouseJoin.objects.filter(team_id=team.id)
        .exclude(deleted=True)
        .values_list("field_name", "joining_table_name")
    )
    for field_name, joining_table_name in links:
        try:
            joined = database.get_table(joining_table_name)
        except Exception:
            continue
        if isinstance(joined, SavedQuery) and joined.query not in joined_views.get(field_name, ()):
            joined_views.setdefault(field_name, []).append(joined.query)
    return QueryTagSources(
        expressions={name: tuple(bodies) for name, bodies in expressions.items()},
        joined_views={name: tuple(bodies) for name, bodies in joined_views.items()},
    )


@bounded_compilation
def _expands_a_query_tag(query: ast.AST, database: Database, sources: QueryTagSources) -> bool:
    """Whether the query holds a query tag, or puts one in through a saved view, a saved expression or a view link.

    The scan follows each body that it puts in, so it also finds a tag in a view that an expression reads. It parses
    saved views before HogQL compiles the query, so it charges each view to the compilation budget.
    """
    budget = cast(CompilationBudget, compilation_budget.get())
    seen_tables: set[str] = set()
    seen_names: set[str] = set()
    nodes: list[ast.AST] = [query]
    while nodes:
        finder = _QueryTagFinder()
        finder.visit(nodes.pop())
        if finder.found:
            return True
        views: list[str] = []
        names = finder.names | set(sources.expressions) if finder.spreads else finder.names
        for name in names - seen_names:
            seen_names.add(name)
            nodes.extend(sources.expressions.get(name, ()))
            views.extend(sources.joined_views.get(name, ()))
        for name in finder.tables - seen_tables:
            seen_tables.add(name)
            try:
                table = database.get_table(name)
            except Exception:
                # An unknown table fails at resolution, before any tag in it can expand.
                continue
            if isinstance(table, SavedQuery):
                views.append(table.query)
        for view in views:
            budget.expand_view(view)
            nodes.append(parse_select(view))
    return False


def _calls_a_model(query: ast.AST) -> bool:
    finder = _ModelCallFinder()
    finder.visit(query)
    return finder.found


def _within_row_limit(limit: ast.Expr | None) -> bool:
    # A negative limit counts from the end of the result, so it does not cap the rows.
    return (
        isinstance(limit, ast.Constant)
        and isinstance(limit.value, int)
        and not isinstance(limit.value, bool)
        and 0 <= limit.value <= _CHECK_ROWS
    )


def _with_row_limit(query: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery | ast.SelectSetQuery:
    limited = clone_expr(query)
    for select in extract_select_queries(limited):
        if not _within_row_limit(select.limit):
            select.limit = ast.Constant(value=_CHECK_ROWS)
        if select.limit_by is not None and not _within_row_limit(select.limit_by.n):
            select.limit_by.n = ast.Constant(value=_CHECK_ROWS)
        # WITH TIES returns every row tied at the limit, and a percent sign makes the limit a share of the rows. The
        # limit would then not bound the result.
        select.limit_with_ties = None
        select.limit_percent = None
    return limited


def check_definition(
    team: Team, database: Database, definition: str, tag_sources: QueryTagSources | None = None
) -> DefinitionCheck:
    """Resolve the definition in the team's schema, then run it with a short time limit and a small row limit.

    ``database`` is the team's HogQL database, and ``tag_sources`` comes from ``query_tag_sources``. A run builds both
    once for all of its checks.
    """
    try:
        query = parse_select(definition)
        # A metric is plain SQL, so a definition that would run a query runner during resolution fails unresolved.
        if _expands_a_query_tag(query, database, tag_sources or QueryTagSources()):
            return DefinitionCheck(outcome=CheckOutcome.FAILED, error_type="QueryTag")
        # The resolution and the run apply the same modifiers. Two of them would start ClickHouse work outside the check's
        # limits, so they are off. On-demand preaggregation writes intermediate results with its own settings. Cohort
        # inlining can look up the earliest event of the team first, so a cohort reads its stored members instead.
        modifiers = create_default_modifiers_for_team(team).model_copy(
            update={
                "usePreaggregatedIntermediateResults": False,
                "inlineCohortCalculation": InlineCohortCalculation.OFF,
            }
        )
        # The resolution that saving a metric uses. It raises for an unknown table or column. It also expands the saved
        # views and the saved expressions that the definition reads, and their bodies can hold a call to a model.
        resolved = prepare_ast_for_printing(
            node=clone_expr(query),
            context=HogQLContext(team_id=team.id, enable_select_queries=True, database=database, modifiers=modifiers),
            dialect="clickhouse",
        )
        # The check needs no answer from a model, so it runs no definition that calls one. Only the printer calls the
        # model of ``embedText``, and nothing is printed yet.
        if resolved is None or _calls_a_model(query) or _calls_a_model(resolved):
            return DefinitionCheck(outcome=CheckOutcome.PASSED)
        with tags_context(product=Product.DATA_CATALOG, feature=Feature.ENRICHMENT, team_id=team.id):
            execute_hogql_query(
                query=_with_row_limit(query),
                team=team,
                query_type="DataCatalogDefinitionCheck",
                # The weekly run is background work, and no person waits for the result.
                workload=Workload.OFFLINE,
                settings=_CHECK_SETTINGS,
                limit_context=LimitContext.DATA_CATALOG,
                modifiers=modifiers,
                context=HogQLContext(team_id=team.id, database=database),
            )
    except Exception as error:
        return DefinitionCheck(outcome=check_outcome(error), error_type=type(error).__name__)
    return DefinitionCheck(outcome=CheckOutcome.PASSED)


def _team_database(team: Team) -> Database:
    # A read of the list hides each suggestion that reads a denied table, so the check needs no reader's scope.
    return Database.create_for(
        team=team, trigger=DatabaseBuildTrigger.DEFINITION_CHECK, bypass_warehouse_access_control=True
    )


async def check_definitions(
    *,
    team: Team,
    definitions: Mapping[str, str],
    heartbeat: Callable[[], None],
    may_continue: Callable[[], Awaitable[bool]] | None = None,
) -> dict[str, DefinitionCheck]:
    """The check of each definition, by its key in ``definitions``. ``heartbeat`` runs after each check.

    A check starts only while ``may_continue`` returns True, so a definition left out has no check.
    """
    if not definitions:
        return {}
    database = await database_sync_to_async(_team_database, thread_sensitive=False)(team)
    tag_sources = await database_sync_to_async(query_tag_sources, thread_sensitive=False)(team, database)
    heartbeat()
    semaphore = asyncio.Semaphore(_CHECK_CONCURRENCY)
    checks: dict[str, DefinitionCheck] = {}

    async def check(key: str, definition: str) -> None:
        async with semaphore:
            if may_continue is not None and not await may_continue():
                return
            checks[key] = await database_sync_to_async(check_definition, thread_sensitive=False)(
                team, database, definition, tag_sources
            )
        heartbeat()

    await asyncio.gather(*(check(key, definition) for key, definition in definitions.items()))
    return checks
