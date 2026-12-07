"""Check a drafted metric definition against the team's data before the proposed metrics flow stores it.

A definition that names a table or a column the team does not have, or that errors when it runs, is not a metric
that a person can save and run. A definition that runs out of time or memory is valid, only heavy, so it stays.
"""

import asyncio
from collections.abc import Callable, Mapping
from enum import StrEnum

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings, LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import SavedQuery
from posthog.hogql.errors import BaseHogQLError, ImpossibleASTError, ServerConfigurationQueryError, TransientQueryError
from posthog.hogql.functions.prompt_jev import is_decision_call
from posthog.hogql.hogqlx import HOGQLX_COMPONENTS, HOGQLX_TAGS
from posthog.hogql.parser import parse_select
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
    """Finds the query tags, such as ``<TrendsQuery ... />``, and the tables that the query reads.

    The resolver expands a query tag through its query runner, and a runner can read ClickHouse to build its query.
    """

    def __init__(self) -> None:
        self.found = False
        self.tables: set[str] = set()

    def visit_hogqlx_tag(self, node: ast.HogQLXTag) -> None:
        if node.kind not in HOGQLX_TAGS and node.kind not in HOGQLX_COMPONENTS:
            self.found = True
        super().visit_hogqlx_tag(node)

    def visit_join_expr(self, node: ast.JoinExpr) -> None:
        if isinstance(node.table, ast.Field):
            self.tables.add(".".join(str(part) for part in node.table.chain))
        super().visit_join_expr(node)


def _expands_a_query_tag(query: ast.AST, database: Database, seen: set[str]) -> bool:
    """Whether the query, or a saved view that it reads, holds a query tag."""
    finder = _QueryTagFinder()
    finder.visit(query)
    if finder.found:
        return True
    for name in finder.tables - seen:
        seen.add(name)
        try:
            table = database.get_table(name)
        except Exception:
            # An unknown table fails at resolution, before any tag in it can expand.
            continue
        if isinstance(table, SavedQuery) and _expands_a_query_tag(parse_select(table.query), database, seen):
            return True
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


def check_definition(team: Team, database: Database, definition: str) -> DefinitionCheck:
    """Resolve the definition in the team's schema, then run it with a short time limit and a small row limit.

    ``database`` is the team's HogQL database, built once for every check of a run.
    """
    try:
        query = parse_select(definition)
        # A metric is plain SQL, so a definition that would run a query runner during resolution fails unresolved.
        if _expands_a_query_tag(query, database, set()):
            return DefinitionCheck(outcome=CheckOutcome.FAILED, error_type="QueryTag")
        # The resolution that saving a metric uses. It raises for an unknown table or column. It also expands the saved
        # views and the saved expressions that the definition reads, and their bodies can hold a call to a model.
        resolved = prepare_ast_for_printing(
            node=clone_expr(query),
            context=HogQLContext(team_id=team.id, enable_select_queries=True, database=database),
            dialect="clickhouse",
        )
        # The check needs no answer from a model, so it runs no definition that calls one. Only the printer calls the
        # model of ``embedText``, and nothing is printed yet.
        if resolved is None or _calls_a_model(resolved):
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
    *, team: Team, definitions: Mapping[str, str], heartbeat: Callable[[], None]
) -> dict[str, DefinitionCheck]:
    """The check of each definition, by its key in ``definitions``. ``heartbeat`` runs after each check."""
    if not definitions:
        return {}
    database = await database_sync_to_async(_team_database, thread_sensitive=False)(team)
    heartbeat()
    semaphore = asyncio.Semaphore(_CHECK_CONCURRENCY)
    checks: dict[str, DefinitionCheck] = {}

    async def check(key: str, definition: str) -> None:
        async with semaphore:
            checks[key] = await database_sync_to_async(check_definition, thread_sensitive=False)(
                team, database, definition
            )
        heartbeat()

    await asyncio.gather(*(check(key, definition) for key, definition in definitions.items()))
    return checks
