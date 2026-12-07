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
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast, prepare_ast_for_printing
from posthog.hogql.visitor import clone_expr

from posthog.models import User


def assert_user_can_read_sql(sql: str, team_id: int, user: User, database: Database | None = None) -> None:
    """Raise PermissionDenied unless `user` can read everything `sql` selects from.

    Raise ValidationError when `sql` does not resolve for a reason other than access.

    Pass `database` to reuse an already-built user-scoped schema; building one is the dominant
    cost, so callers checking several queries should build once and share it.
    """
    if not sql.strip():
        raise exceptions.ValidationError("Query is missing.")

    try:
        resolve_select_as_user(parse_select(sql), team_id, user, database=database)
    except TableAccessDeniedError as err:
        raise exceptions.PermissionDenied(str(err))
    except (ExposedHogQLError, ResolutionError) as err:
        # A query that no longer resolves, such as one reading a renamed column, can't be safely
        # published either, but the user is not denied anything, so it is a bad request.
        raise exceptions.ValidationError(str(err))


def resolve_select_as_user(
    node: ast.SelectQuery | ast.SelectSetQuery, team_id: int, user: User, database: Database | None = None
) -> None:
    """Resolve `node` against `user`'s schema, raising TableAccessDeniedError on anything they can't read."""
    context = HogQLContext(team_id=team_id, user=user, enable_select_queries=True, database=database)
    # Resolution is where access is enforced, so this doesn't need to print.
    prepare_ast_for_printing(node=node, context=context, dialect="clickhouse")


def reads_properties_masked_for_user(
    node: ast.SelectQuery | ast.SelectSetQuery, team_id: int, user: User, database: Database | None = None
) -> bool:
    """Whether `node` reads a property restricted for `user` but not for the team default."""
    from products.access_control.backend.facade.api import (  # noqa: PLC0415
        get_restricted_properties_with_group_type_index_for_team,
    )

    masked_for_user = get_restricted_properties_with_group_type_index_for_team(
        user=user, team_id=team_id
    ) - get_restricted_properties_with_group_type_index_for_team(user=None, team_id=team_id)
    if not masked_for_user:
        return False

    def print_with(restricted_properties: set) -> str:
        context = HogQLContext(
            team_id=team_id,
            user=user,
            enable_select_queries=True,
            database=database,
            restricted_properties=restricted_properties,
        )
        clickhouse_sql, _ = prepare_and_print_ast(
            clone_expr(node, clear_types=True), context=context, dialect="clickhouse"
        )
        return clickhouse_sql

    return print_with(masked_for_user) != print_with(set())
