"""Check that a user's access control lets them read everything a HogQL query selects from.

Enforcement lives in the schema: Database.create_for(user) leaves out tables and views the user
is denied, so resolving a query against it fails on anything they can't read - including tables
reached through nested views. Extracting table names and checking them individually would miss
those, so resolution is the only faithful definition of "what this query reads".
"""

from rest_framework import exceptions

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import ExposedHogQLError, ResolutionError, TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast, prepare_ast_for_printing
from posthog.hogql.visitor import clone_expr

from posthog.dataclasses import frozen
from posthog.models import Team, User


def assert_user_can_read_sql(sql: str, team_id: int, user: User, database: Database | None = None) -> HogQLContext:
    """Raise PermissionDenied unless `user` can read everything `sql` selects from, and return the context it resolved in.

    Raise ValidationError when `sql` does not resolve for a reason other than access.

    Pass `database` to reuse an already-built user-scoped schema; building one is the dominant
    cost, so callers checking several queries should build once and share it.
    """
    if not sql.strip():
        raise exceptions.ValidationError("Query is missing.")

    try:
        return resolve_select_as_user(parse_select(sql), team_id, user, database=database)
    except TableAccessDeniedError as err:
        raise exceptions.PermissionDenied(str(err))
    except (ExposedHogQLError, ResolutionError) as err:
        # A query that no longer resolves, such as one reading a renamed column, can't be safely
        # published either, but the user is not denied anything, so it is a bad request.
        raise exceptions.ValidationError(str(err))


def resolve_select_as_user(
    node: ast.SelectQuery | ast.SelectSetQuery, team_id: int, user: User, database: Database | None = None
) -> HogQLContext:
    """Resolve `node` against `user`'s schema, raising TableAccessDeniedError on anything they can't read."""
    context = HogQLContext(team_id=team_id, user=user, enable_select_queries=True, database=database)
    # Resolution is where access is enforced, so this doesn't need to print.
    prepare_ast_for_printing(node=clone_expr(node, clear_types=True), context=context, dialect="clickhouse")
    return context


def reads_differently_without_user(
    node: ast.SelectQuery | ast.SelectSetQuery, team_id: int, user: User, database: Database | None = None
) -> bool:
    """Whether `node` reads other data for `user` than for a userless run that skips warehouse access control."""
    modifiers = create_default_modifiers_for_team(Team.objects.get(pk=team_id))
    as_user = HogQLContext(
        team_id=team_id, user=user, enable_select_queries=True, database=database, modifiers=modifiers
    )
    without_user = HogQLContext(
        team_id=team_id,
        enable_select_queries=True,
        modifiers=modifiers,
        bypass_warehouse_access_control=True,
        database=Database.create_for(team_id=team_id, bypass_warehouse_access_control=True),
    )
    read_as_user = _printed_read(node, as_user)
    if read_as_user.external_tables:
        raise QueryTimeTableError(QUERY_TIME_TABLE_MESSAGE)
    try:
        return read_as_user != _printed_read(node, without_user)
    except (ExposedHogQLError, ResolutionError):
        return True


QUERY_TIME_TABLE_MESSAGE = "This view reads tables built when the query runs, such as system.information_schema."


class QueryTimeTableError(ExposedHogQLError):
    pass


@frozen
class _PrintedRead:
    clickhouse_sql: str
    values: dict
    external_tables: dict


def _printed_read(node: ast.SelectQuery | ast.SelectSetQuery, context: HogQLContext) -> _PrintedRead:
    clickhouse_sql, _ = prepare_and_print_ast(clone_expr(node, clear_types=True), context=context, dialect="clickhouse")
    return _PrintedRead(clickhouse_sql=clickhouse_sql, values=context.values, external_tables=context.external_tables)
