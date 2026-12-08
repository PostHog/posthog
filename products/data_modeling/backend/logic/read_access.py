"""The read-access check a run or a cadence change makes on a saved query's sources."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from django.db import transaction

from rest_framework import exceptions

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import ExpressionField, LazyJoin
from posthog.hogql.database.schema.information_schema import reads_catalog_rows
from posthog.hogql.database.utils import get_join_field_chain
from posthog.hogql.errors import ExposedHogQLError, ResolutionError, TransientQueryError
from posthog.hogql.functions.prompt_jev import is_decision_call
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_expr, parse_select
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
from products.data_modeling.backend.facade.system_tables import DATA_MODELING_ALLOWED_SYSTEM_TABLES

from ..models.datawarehouse_saved_query import DataWarehouseSavedQuery
from .incremental_filter import bind_window_start_sql
from .node_suspension import unsuspend_saved_query
from .saved_query_dag_sync import materializes

PROPERTY_DENIED = "You don't have access to a property this query reads."
ROWS_DENIED = "You don't have access to some rows this query reads."
CATALOG_DENIED = "Only organization admins can save or schedule a view that reads system.information_schema."
JOIN_DEPENDENT_DENIED = "A scheduled view that reads this join would read data you don't have access to."
EXPRESSION_DEPENDENT_DENIED = "A scheduled view that reads this expression would read data you don't have access to."
FIELD_DENIED = "You don't have access to a field this query reads."


class ReadCheckUnavailable(exceptions.APIException):
    status_code = 503
    default_detail = "Checking access to this query took too long. Try again."
    default_code = "read_check_unavailable"


def assert_user_can_read_saved_query(
    saved_query: DataWarehouseSavedQuery,
    user: User,
    *,
    sql: str | None = None,
    database: Database | None = None,
    worker_database: Database | None = None,
) -> None:
    """Raise PermissionDenied unless `user` can read everything the saved query selects from.

    The check reads `saved_query.sql`, which binds the incremental window start to NULL. The stored
    text leaves it unbound, and an unbound placeholder fails resolution as an unknown column.
    """
    sql = bind_window_start_sql(_stored_query_text(saved_query) if sql is None else sql)
    team_id = saved_query.team_id
    if database is None:
        database = Database.create_for(team_id=team_id, user=user)
    with _replaced_tables_restored(database):
        assert_user_can_read_sql(sql, team_id, user, database=database)
    team = saved_query.team
    user_query = _assert_reads_nothing_hidden_from(user, sql, team, database, _properties_denied_only_to(user, team_id))
    _assert_worker_compiles_the_same(sql, team, worker_database or build_worker_database(team), user_query)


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


def assert_user_can_read_pending_expression(
    probe_sql: str,
    team_id: int,
    user: User,
    *,
    database: Database,
    table_name: str,
    field_name: str,
    expression: str,
) -> None:
    """Raise PermissionDenied unless `user` can read `probe_sql` and the worker, given the pending expression, compiles it the same."""
    team = Team.objects.get(pk=team_id)
    _assert_environment_reads_pending_expression(probe_sql, team, user, database, table_name, field_name, expression)
    for environment in Team.objects.filter(project_id=team.project_id).exclude(pk=team.pk):
        _assert_other_environment_reads_pending_expression(
            probe_sql, environment, user, table_name, field_name, expression
        )


def _assert_other_environment_reads_pending_expression(
    probe_sql: str, environment: Team, user: User, table_name: str, field_name: str, expression: str
) -> None:
    database = Database.create_for(team=environment, user=user)
    if not database.has_table(table_name):
        return
    fields = database.get_table(table_name).fields
    if field_name in fields and not isinstance(fields[field_name], ExpressionField):
        raise exceptions.ValidationError(
            {
                "field_name": [
                    f'Field "{field_name}" already exists on table "{table_name}" in another environment of this project.'
                ]
            }
        )
    fields[field_name] = _pending_expression_field(field_name, expression)
    _assert_environment_reads_pending_expression(
        probe_sql, environment, user, database, table_name, field_name, expression
    )


def _assert_environment_reads_pending_expression(
    probe_sql: str,
    team: Team,
    user: User,
    database: Database,
    table_name: str,
    field_name: str,
    expression: str,
) -> None:
    user_query = _assert_reads_nothing_hidden_from(
        user, probe_sql, team, database, _properties_denied_only_to(user, team.pk)
    )
    worker_database = build_worker_database(team)
    worker_database.get_table(table_name).fields[field_name] = _pending_expression_field(field_name, expression)
    _assert_worker_compiles_the_same(probe_sql, team, worker_database, user_query)


def _pending_expression_field(field_name: str, expression: str) -> ExpressionField:
    return ExpressionField(name=field_name, expr=parse_expr(expression), isolate_scope=True)


@contextmanager
def checked_expression_write(team_id: int, user: User) -> Iterator[None]:
    """Keep the expression write made inside the block only if `user` can read what the scheduled views it changes read, in every environment of the project."""
    project_id = Team.objects.values_list("project_id", flat=True).get(pk=team_id)
    with transaction.atomic():
        previous_worker_databases = [
            (environment, build_worker_database(environment))
            for environment in Team.objects.filter(project_id=project_id)
            if _materialized_views(environment.pk)
        ]
        yield
        for environment, previous_worker_database in previous_worker_databases:
            _assert_changed_views_read_nothing_hidden(
                environment, user, previous_worker_database, None, EXPRESSION_DEPENDENT_DENIED
            )


def _assert_worker_compiles_the_same(
    sql: str, team: Team, worker_database: Database, user_query: tuple[str, dict[str, Any]]
) -> None:
    worker_query = _worker_compiled_query(sql, team, worker_database)
    if worker_query is not None and worker_query != user_query:
        raise exceptions.PermissionDenied(FIELD_DENIED)


@contextmanager
def checked_join_write(
    team_id: int, user: User, *, source_table_name: str, field_name: str, joining_table_key: str
) -> Iterator[None]:
    """Keep the join write made inside the block only if `user` can read what the join and the scheduled views it changes read."""
    team = Team.objects.get(pk=team_id)
    with transaction.atomic():
        previous_worker_database = build_worker_database(team)
        _assert_join_field_name_is_free(previous_worker_database, source_table_name, field_name)
        yield
        user_database = Database.create_for(team=team, user=user)
        assert_user_can_read_query_properties(
            _join_probe_sql(source_table_name, field_name, joining_table_key), team_id, user, database=user_database
        )
        _assert_changed_views_read_nothing_hidden(
            team, user, previous_worker_database, user_database, JOIN_DEPENDENT_DENIED
        )


@contextmanager
def checked_join_removal(team_id: int, user: User) -> Iterator[None]:
    """Keep the join removal made inside the block only if `user` can read what the scheduled views it changes read."""
    team = Team.objects.get(pk=team_id)
    with transaction.atomic():
        if not _materialized_views(team.pk):
            yield
            return
        previous_worker_database = build_worker_database(team)
        yield
        _assert_changed_views_read_nothing_hidden(team, user, previous_worker_database, None, JOIN_DEPENDENT_DENIED)


def _assert_join_field_name_is_free(worker_database: Database, source_table_name: str, field_name: str) -> None:
    if not worker_database.has_table(source_table_name):
        return
    field = worker_database.get_table(source_table_name).fields.get(field_name)
    if field is not None and not isinstance(field, LazyJoin):
        raise exceptions.ValidationError(f'Field name "{field_name}" already exists on table "{source_table_name}"')


def _join_probe_sql(source_table_name: str, field_name: str, joining_table_key: str) -> str:
    joined_field = get_join_field_chain(joining_table_key)
    if joined_field is None:
        raise exceptions.ValidationError(f"Join key {joining_table_key} must be a table field")
    return parse_select(
        "SELECT {joined} FROM {source_table}",
        placeholders={
            "joined": ast.Field(chain=[field_name, *joined_field]),
            "source_table": parse_expr(source_table_name),
        },
    ).to_hogql()


def _assert_changed_views_read_nothing_hidden(
    team: Team,
    user: User,
    previous_worker_database: Database,
    user_database: Database | None,
    denied_message: str,
) -> None:
    worker_database = build_worker_database(team)
    for saved_query in _materialized_views(team.pk):
        sql = bind_window_start_sql(_stored_query_text(saved_query))
        run_now = _worker_run_inputs(sql, team, worker_database)
        if run_now is None or run_now == _worker_run_inputs(sql, team, previous_worker_database):
            continue
        user_database = user_database or Database.create_for(team=team, user=user)
        try:
            assert_user_can_read_saved_query(saved_query, user, database=user_database, worker_database=worker_database)
        except (exceptions.PermissionDenied, exceptions.ValidationError):
            raise exceptions.PermissionDenied(denied_message)


def build_worker_database(team: Team) -> Database:
    """Build the catalog the materialization worker compiles a team's views against."""
    return Database.create_for(
        team=team,
        modifiers=create_default_modifiers_for_team(team),
        bypass_warehouse_access_control=True,
        allowed_system_tables=DATA_MODELING_ALLOWED_SYSTEM_TABLES,
        trigger="materialization_read_check",
    )


def _worker_compiled_query(sql: str, team: Team, database: Database) -> tuple[str, dict[str, Any]] | None:
    try:
        return _compiled_query(sql, _worker_context(team, database))
    except exceptions.ValidationError:
        return None


def _worker_run_inputs(
    sql: str, team: Team, database: Database
) -> tuple[tuple[str, dict[str, Any]], dict[str, Any]] | None:
    context = _worker_context(team, database)
    try:
        return _compiled_query(sql, context), dict(context.external_tables)
    except exceptions.ValidationError:
        return None


def _worker_context(team: Team, database: Database) -> HogQLContext:
    return HogQLContext(
        team_id=team.pk,
        enable_select_queries=True,
        database=database,
        modifiers=create_default_modifiers_for_team(team),
        restricted_properties=set(),
    )


def _materialized_views(team_id: int) -> list[DataWarehouseSavedQuery]:
    live = (
        DataWarehouseSavedQuery.objects.filter(team_id=team_id).exclude(deleted=True).select_related("managed_viewset")
    )
    return [saved_query for saved_query in live if materializes(saved_query)]


def _assert_reads_nothing_hidden_from(
    user: User, sql: str, team: Team, database: Database, denied_properties: set[RestrictedProperty]
) -> tuple[str, dict[str, Any]]:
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
    return user_query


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
    assert context.database is not None
    try:
        with _replaced_tables_restored(context.database):
            clickhouse_sql, _ = prepare_and_print_ast(
                parse_select(sql),
                context=context,
                dialect="clickhouse",
                prepared_ast_transform=_decision_inputs_as_tuples,
            )
    except TransientQueryError:
        raise ReadCheckUnavailable()
    except (ExposedHogQLError, ResolutionError) as err:
        raise exceptions.ValidationError(str(err))
    return clickhouse_sql, context.values


@contextmanager
def _replaced_tables_restored(database: Database) -> Iterator[None]:
    tables_before = dict(database.tables.children)
    try:
        yield
    finally:
        for name, table in tables_before.items():
            if database.tables.children.get(name) is not table:
                database.tables.add_child(table, table_conflict_mode="override", children_conflict_mode="override")


def _decision_inputs_as_tuples(node: ast.SelectQuery | ast.SelectSetQuery) -> ast.SelectQuery | ast.SelectSetQuery:
    _DecisionInputsAsTuples().visit(node)
    return node


class _DecisionInputsAsTuples(TraversingVisitor):
    def visit_call(self, node: ast.Call) -> None:
        super().visit_call(node)
        if is_decision_call(node.name):
            node.name = "tuple"
            node.args = node.args[:1]
