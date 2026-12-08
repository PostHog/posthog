"""The read-access check a run or a cadence change makes on a saved query's sources."""

from typing import Any
from uuid import UUID

from django.db import transaction

from rest_framework import exceptions

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.schema.information_schema import reads_catalog_rows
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
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action
from products.data_modeling.backend.facade.contracts import MaterializationEngine

from ..models.datawarehouse_saved_query import DataWarehouseSavedQuery
from .incremental_filter import bind_window_start_sql
from .node_suspension import unsuspend_saved_query
from .saved_query_dag_sync import materializes
from .saved_query_reads import dependent_saved_query_ids

PROPERTY_DENIED = "You don't have access to a property this query reads."
ROWS_DENIED = "You don't have access to some rows this query reads."
CATALOG_DENIED = "Only organization admins can save or schedule a view that reads system.information_schema."
JOIN_DEPENDENT_DENIED = "A scheduled view that reads this join would read data you don't have access to."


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
    if database is None:
        database = Database.create_for(team_id=team_id, user=user)
    assert_user_can_read_sql(sql, team_id, user, database=database)
    _assert_reads_nothing_hidden_from(user, sql, saved_query.team, database, _properties_denied_only_to(user, team_id))


def assert_user_can_read_locked_saved_query(team_id: int, saved_query_id: UUID, user: User) -> None:
    """Lock the saved query's row, then check `user` can read the query stored under that lock."""
    assert_user_can_read_saved_query(_lock_saved_query(team_id, saved_query_id), user)


def resume_saved_query(
    team_id: int, saved_query_id: UUID, user: User, *, engine: MaterializationEngine | None = None
) -> int:
    """Clear the saved query's suspension once `user` can read the query stored when it is cleared."""
    with transaction.atomic():
        saved_query = _lock_saved_query(team_id, saved_query_id)
        assert_user_can_read_saved_query(saved_query, user)
        return unsuspend_saved_query(saved_query, engine=engine)


def _lock_saved_query(team_id: int, saved_query_id: UUID) -> DataWarehouseSavedQuery:
    try:
        return (
            DataWarehouseSavedQuery.objects.select_for_update(no_key=True)
            .exclude(deleted=True)
            .get(team_id=team_id, pk=saved_query_id)
        )
    except DataWarehouseSavedQuery.DoesNotExist:
        raise exceptions.NotFound()


def assert_user_can_read_query_properties(sql: str, team_id: int, user: User, *, database: Database) -> None:
    """Raise PermissionDenied when `sql` reads a property or rows hidden from `user` but not from the whole team."""
    _assert_reads_nothing_hidden_from(
        user, sql, Team.objects.get(pk=team_id), database, _properties_denied_only_to(user, team_id)
    )


def assert_user_can_read_scheduled_views_through_join(
    team_id: int, user: User, field_name: str, *, database: Database
) -> None:
    """Raise PermissionDenied when a materialized view that reads `field_name`, as `database` defines it, reads data hidden from `user`."""
    for saved_query in _materialized_views_reading(team_id, field_name):
        try:
            assert_user_can_read_saved_query(saved_query, user, database=database)
        except exceptions.ValidationError:
            continue
        except exceptions.PermissionDenied:
            raise exceptions.PermissionDenied(JOIN_DEPENDENT_DENIED)


def _materialized_views_reading(team_id: int, field_name: str) -> list[DataWarehouseSavedQuery]:
    live = DataWarehouseSavedQuery.objects.filter(team_id=team_id).exclude(deleted=True)
    reached = set(live.filter(query__query__icontains=field_name).values_list("id", flat=True))
    frontier = set(reached)
    while frontier:
        downstream = set().union(*dependent_saved_query_ids(team_id, frontier).values())
        frontier = downstream - reached
        reached |= frontier
    return [saved_query for saved_query in live.filter(id__in=reached) if materializes(saved_query)]


def _assert_reads_nothing_hidden_from(
    user: User, sql: str, team: Team, database: Database, denied_properties: set[RestrictedProperty]
) -> None:
    modifiers = create_default_modifiers_for_team(team)
    user_context = _print_context(team.pk, user, database, modifiers, denied_properties)
    user_query = _compiled_query(sql, user_context)
    if user_context.access_control_restricted_resources:
        raise exceptions.PermissionDenied(ROWS_DENIED)
    if reads_catalog_rows(user_context) and not _is_organization_admin(user, team):
        raise exceptions.PermissionDenied(CATALOG_DENIED)
    if denied_properties and user_query != _compiled_query(
        sql, _print_context(team.pk, user, database, modifiers, set())
    ):
        raise exceptions.PermissionDenied(PROPERTY_DENIED)


def _is_organization_admin(user: User, team: Team) -> bool:
    return authorization.check(
        resource=Resource.organization(team.organization_id), action=Action.EDIT, subject=Subject(user_id=user.pk)
    )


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
    database: Database,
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


def _compiled_query(sql: str, context: HogQLContext) -> tuple[str, dict[str, Any]]:
    try:
        clickhouse_sql, _ = prepare_and_print_ast(
            parse_select(sql), context=context, dialect="clickhouse", prepared_ast_transform=_decision_inputs_as_tuples
        )
    except (ExposedHogQLError, ResolutionError) as err:
        raise exceptions.ValidationError(str(err))
    return clickhouse_sql, context.values


def _decision_inputs_as_tuples(node: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery | ast.SelectSetQuery:
    _DecisionInputsAsTuples().visit(node)
    return node


class _DecisionInputsAsTuples(TraversingVisitor):
    def visit_call(self, node: ast.Call) -> None:
        super().visit_call(node)
        if is_decision_call(node.name):
            node.name = "tuple"
            node.args = node.args[:1]
