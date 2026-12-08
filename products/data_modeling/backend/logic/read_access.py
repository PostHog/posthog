"""The read-access check a run or a cadence change makes on a saved query's sources."""

from rest_framework import exceptions

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import ExposedHogQLError, ResolutionError
from posthog.hogql.functions.prompt_jev import is_decision_call
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.visitor import TraversingVisitor

from posthog.models import Team, User
from posthog.rbac.query_access import assert_user_can_read_sql

from products.access_control.backend.facade.api import get_restricted_properties_with_group_type_index_for_team

from ..models.datawarehouse_saved_query import DataWarehouseSavedQuery
from .incremental_filter import bind_window_start_sql

PROPERTY_DENIED = "You don't have access to a property this query reads."


def assert_user_can_read_saved_query(
    saved_query: DataWarehouseSavedQuery,
    user: User,
    *,
    sql: str | None = None,
    database: Database | None = None,
) -> None:
    """Raise PermissionDenied unless `user` can read everything the saved query selects from.

    The check reads `saved_query.sql`, which binds the incremental window start to NULL. The stored
    text leaves it unbound, and an unbound placeholder fails resolution as an unknown column.
    """
    sql = bind_window_start_sql(_stored_query_text(saved_query) if sql is None else sql)
    team_id = saved_query.team_id
    denied_properties = _properties_denied_only_to(user, team_id)
    if denied_properties and database is None:
        database = Database.create_for(team_id=team_id, user=user)
    assert_user_can_read_sql(sql, team_id, user, database=database)
    if denied_properties:
        _assert_reads_no_denied_property(sql, saved_query.team, user, database, denied_properties)


def assert_user_can_read_query_properties(sql: str, team_id: int, user: User, *, database: Database) -> None:
    """Raise PermissionDenied when `sql` reads a property denied to `user` but not to the whole team."""
    denied_properties = _properties_denied_only_to(user, team_id)
    if denied_properties:
        _assert_reads_no_denied_property(sql, Team.objects.get(pk=team_id), user, database, denied_properties)


def _assert_reads_no_denied_property(
    sql: str, team: Team, user: User, database: Database | None, denied_properties: set[RestrictedProperty]
) -> None:
    modifiers = create_default_modifiers_for_team(team)
    masked_sql = _clickhouse_sql(sql, _print_context(team.pk, user, database, modifiers, denied_properties))
    if masked_sql != _clickhouse_sql(sql, _print_context(team.pk, user, database, modifiers, set())):
        raise exceptions.PermissionDenied(PROPERTY_DENIED)


def _stored_query_text(saved_query: DataWarehouseSavedQuery) -> str:
    query = saved_query.query
    if not isinstance(query, dict) or not isinstance(query.get("query"), str):
        raise exceptions.ValidationError("Query is missing.")
    return query["query"]


def _properties_denied_only_to(user: User, team_id: int) -> set[RestrictedProperty]:
    return get_restricted_properties_with_group_type_index_for_team(
        user=user, team_id=team_id
    ) - get_restricted_properties_with_group_type_index_for_team(user=None, team_id=team_id)


def _print_context(
    team_id: int,
    user: User,
    database: Database | None,
    modifiers: HogQLQueryModifiers,
    masked_properties: set[RestrictedProperty],
) -> HogQLContext:
    return HogQLContext(
        team_id=team_id,
        user=user,
        enable_select_queries=True,
        database=database,
        modifiers=modifiers,
        restricted_properties=masked_properties,
    )


def _clickhouse_sql(sql: str, context: HogQLContext) -> str:
    try:
        clickhouse_sql, _ = prepare_and_print_ast(
            parse_select(sql), context=context, dialect="clickhouse", prepared_ast_transform=_decision_inputs_as_tuples
        )
    except (ExposedHogQLError, ResolutionError) as err:
        raise exceptions.ValidationError(str(err))
    return clickhouse_sql


def _decision_inputs_as_tuples(node: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery | ast.SelectSetQuery:
    _DecisionInputsAsTuples().visit(node)
    return node


class _DecisionInputsAsTuples(TraversingVisitor):
    def visit_call(self, node: ast.Call) -> None:
        super().visit_call(node)
        if is_decision_call(node.name):
            node.name = "tuple"
            node.args = node.args[:1]
