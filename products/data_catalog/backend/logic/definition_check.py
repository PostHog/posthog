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
from posthog.hogql.errors import (
    BaseHogQLError,
    ImpossibleASTError,
    QueryError,
    ServerConfigurationQueryError,
    TransientQueryError,
)
from posthog.hogql.functions.prompt_jev import is_decision_call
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
_CHECK_SETTINGS = HogQLGlobalSettings(
    timeout_overflow_mode="throw", max_result_bytes=_CHECK_RESULT_BYTES, result_overflow_mode="throw"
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
        # WITH TIES returns every row tied at the limit, so the limit would bound nothing.
        select.limit_with_ties = None
    return limited


def check_definition(team: Team, database: Database, definition: str) -> DefinitionCheck:
    """Resolve the definition in the team's schema, then run it with a short time limit and a small row limit.

    ``database`` is the team's HogQL database, built once for every check of a run.
    """
    try:
        query = parse_select(definition)
        # The resolution that a person's query gets before it prints for ClickHouse. The HogQL dialect sends no query
        # to ClickHouse, so a definition that does not resolve never reaches ClickHouse.
        resolution = HogQLContext(team_id=team.id, enable_select_queries=True, database=database)
        resolved = prepare_ast_for_printing(node=clone_expr(query), context=resolution, dialect="hogql")
        # The HogQL dialect records an unknown column as an error and goes on, where the ClickHouse dialect raises.
        if resolution.errors:
            raise QueryError(resolution.errors[0].message)
        # The check needs no answer from a model, so it runs no definition that calls one. The resolved query also
        # holds the body of each saved view that the definition reads.
        if resolved is not None and _calls_a_model(resolved):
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
