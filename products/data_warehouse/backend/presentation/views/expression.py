import hashlib
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING, Any, Optional, cast

from django.core.validators import RegexValidator
from django.db import IntegrityError, connection, transaction

from rest_framework import filters, response, serializers, viewsets

from posthog.hogql import ast
from posthog.hogql.constants import HogQLDialect
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import ExpressionField, Table
from posthog.hogql.direct_connection import resolve_database_for_connection
from posthog.hogql.direct_sql import get_adapter_for_source
from posthog.hogql.errors import BaseHogQLError, ExposedHogQLError
from posthog.hogql.parser import parse_expr
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.transforms.flag_calls_from_flag_evaluations import expression_field_reading_flag_calls_from_events

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.models.user import User

from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin
from products.data_modeling.backend.facade import api as modeling_api
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.data_tools.backend.facade.models import DataWarehouseExpression

if TYPE_CHECKING:
    from posthog.hogql.database.database import Database

    from posthog.models.team import Team

    from products.warehouse_sources.backend.facade.models import ExternalDataSource

# Same simple-identifier shape as `escape_hogql_identifier`. A whitelist rather than a
# blacklist: names outside it range from unqueryable to actively dangerous ("*" resolves
# as a wildcard, so an injected "*" field would smuggle a bare star into every teammate's
# SELECT * and expose hidden physical columns).
FIELD_NAME_REGEX = r"^[A-Za-z_$][A-Za-z0-9_$]*$"

# Every saved expression is fetched and parsed on every HogQL database build for the team,
# so both per-expression size and total count have to stay bounded.
MAX_EXPRESSION_LENGTH = 10_000
MAX_EXPRESSIONS_PER_TEAM = 500
CATALOG_FIELDS = ("table_name", "field_name", "expression", "connection_id", "deleted")

# First key of the two-key advisory lock serializing per-team cap checks; the second key is the
# team id. Same keying scheme as HealthIssue's upsert lock.
_EXPRESSION_CAP_LOCK_KEY = int.from_bytes(hashlib.sha256(b"dw_expression_cap").digest()[:4], "big", signed=True)


class DataWarehouseExpressionSerializer(serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True)

    class Meta:
        model = DataWarehouseExpression
        fields = [
            "id",
            "deleted",
            "created_by",
            "created_at",
            "table_name",
            "field_name",
            "expression",
            "connection_id",
        ]
        read_only_fields = ["id", "created_by", "created_at"]
        extra_kwargs = {
            "deleted": {"help_text": "Whether this expression has been soft-deleted."},
            "table_name": {"help_text": "Name of the table the expression field is added to, for example events."},
            "field_name": {
                "help_text": "Name of the virtual field the expression is exposed as. Letters, numbers, underscores and $ only, starting with a letter, underscore or $. Must not clash with an existing field on the table.",
                "validators": [
                    RegexValidator(
                        regex=FIELD_NAME_REGEX,
                        message="Field name can only contain letters, numbers, underscores and $, and can't start with a number.",
                    )
                ],
            },
            "expression": {
                "help_text": "HogQL expression evaluated in the context of the table, for example properties.$browser or lower(email).",
                "max_length": MAX_EXPRESSION_LENGTH,
            },
            "connection_id": {
                "help_text": "ExternalDataSource id to scope the expression to that connection's direct-query database. Null applies it to the default warehouse database."
            },
        }

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        instance = cast(Optional[DataWarehouseExpression], self.instance)
        table_name = attrs.get("table_name", instance.table_name if instance else None)
        field_name = attrs.get("field_name", instance.field_name if instance else None)
        expression = attrs.get("expression", instance.expression if instance else None)
        connection_id = attrs.get("connection_id", instance.connection_id if instance else None)
        team = self.context["get_team"]()
        team_id = team.pk

        if not table_name:
            raise serializers.ValidationError({"table_name": ["Table name must not be empty."]})
        if not field_name:
            raise serializers.ValidationError({"field_name": ["Field name must not be empty."]})
        if not expression:
            raise serializers.ValidationError({"expression": ["Expression must not be empty."]})

        # Fast-fail before the expensive probe below; the authoritative, race-safe check runs
        # under an advisory lock inside create()/update().
        if self._becomes_active(attrs) and (instance is None or instance.deleted):
            self._enforce_expression_cap(team_id, instance)

        try:
            source, database = resolve_database_for_connection(
                team=team,
                connection_id=str(connection_id) if connection_id else None,
                user=cast(User, self.context["request"].user),
                error_factory=ValueError,
            )
        except Exception:
            if connection_id:
                raise serializers.ValidationError({"connection_id": ["Invalid connection."]})
            raise
        try:
            table = database.get_table(table_name)
        except Exception:
            raise serializers.ValidationError({"table_name": [f"Invalid table: {table_name}"]})

        # A field that belongs on a view belongs in the view's query, where it is versioned with the
        # view and materialized with it. Matched by saved-query name rather than by HogQL table
        # class: a materialized view resolves to its backing S3 table, so a class check would let
        # materialized views through. A warehouse table sharing the name wins in the catalog, so a
        # name the catalog resolved to a table still takes expressions. Runs after the lookup above,
        # so a view the requester can't read stays indistinguishable from a name that doesn't exist.
        if (
            table_name not in set(database.get_warehouse_table_names())
            and DataWarehouseSavedQuery.objects.filter(team_id=team_id, name=table_name).exclude(deleted=True).exists()
        ):
            raise serializers.ValidationError(
                {
                    "table_name": [
                        f'"{table_name}" is a view. Expressions can only be added to tables. To add a field to a view, edit its query.'
                    ]
                }
            )

        # The field this instance already contributes to the built database is the one name it may keep.
        is_own_field = (
            instance is not None
            and not instance.deleted
            and instance.table_name == table_name
            and instance.field_name == field_name
            and instance.connection_id == connection_id
        )
        if not is_own_field and table.fields.get(field_name) is not None:
            raise serializers.ValidationError(
                {
                    "field_name": [
                        f'Field "{field_name}" already exists on table "{table_name}". Expressions can\'t override existing fields.'
                    ]
                }
            )

        duplicates = DataWarehouseExpression.objects.for_team(team_id).filter(
            table_name=table_name, field_name=field_name, connection_id=connection_id, deleted=False
        )
        if instance is not None:
            duplicates = duplicates.exclude(id=instance.id)
        if duplicates.exists():
            raise serializers.ValidationError(
                {"field_name": [f'An expression named "{field_name}" already exists on table "{table_name}".']}
            )

        # Nothing reads a soft-deleted expression. The probe would refuse one that queries can no longer read.
        if self._becomes_active(attrs) and _changes_catalog(instance, attrs):
            self._probe_expression(expression, field_name, table, table_name, team, source, database)

        return attrs

    def _probe_expression(
        self,
        expression: str,
        field_name: str,
        table: Table,
        table_name: str,
        team: "Team",
        source: "ExternalDataSource | None",
        database: "Database",
    ) -> None:
        try:
            expr_node = parse_expr(expression)
        except ExposedHogQLError as e:
            raise serializers.ValidationError({"expression": [str(e)]})

        # Print a probe query with the new field present on the table. Printing (unlike type
        # resolution) fully expands expression fields, so an unknown column or a recursive
        # expression fails here instead of breaking every later query against the table.
        previous_field = table.fields.get(field_name)
        table.fields[field_name] = ExpressionField(name=field_name, expr=expr_node, isolate_scope=True)
        try:
            dialect: HogQLDialect = "clickhouse"
            if source is not None:
                adapter = get_adapter_for_source(source, team=team)
                dialect = adapter.dialect if adapter is not None and adapter.dialect is not None else "postgres"
            context = HogQLContext(
                team_id=team.pk,
                database=database,
                enable_select_queries=True,
                is_direct_query=source is not None,
            )
            probe_query = ast.SelectQuery(
                select=[ast.Field(chain=[field_name])],
                select_from=ast.JoinExpr(table=ast.Field(chain=cast(list[str | int], table_name.split(".")))),
            )
            if dialect == "trino":
                from posthog.hogql.transforms.trino.manifest import (
                    transpile_hogql_to_trino_with_database,  # noqa: PLC0415 -- load the pure compiler only for Trino expressions
                )

                transpile_hogql_to_trino_with_database(probe_query, database=database)
            else:
                probe_sql = probe_query.to_hogql()
                _, compiled = prepare_and_print_ast(probe_query, context, dialect)
                if (
                    dialect == "clickhouse"
                    and compiled is not None
                    and expression_field_reading_flag_calls_from_events(compiled)
                ):
                    raise serializers.ValidationError(
                        {
                            "expression": [
                                "Expressions can't read $feature_flag_called events from events, because those events are "
                                "moving to posthog.flag_evaluations. Query posthog.flag_evaluations directly instead."
                            ]
                        }
                    )
                if source is None:
                    modeling_api.assert_user_can_read_pending_expression(
                        probe_sql,
                        team.pk,
                        cast(User, self.context["request"].user),
                        database=database,
                        table_name=table_name,
                        field_name=field_name,
                        expression=expression,
                    )
        except ExposedHogQLError as e:
            raise serializers.ValidationError({"expression": [str(e)]})
        except RecursionError:
            raise serializers.ValidationError(
                {"expression": ["Expression can't reference itself, directly or through another expression."]}
            )
        except BaseHogQLError:
            raise serializers.ValidationError(
                {"expression": [f'This expression can\'t be used on table "{table_name}".']}
            )
        finally:
            if previous_field is None:
                table.fields.pop(field_name, None)
            else:
                table.fields[field_name] = previous_field

    def _duplicate_error(self, field_name: str, table_name: str) -> serializers.ValidationError:
        return serializers.ValidationError(
            {"field_name": [f'An expression named "{field_name}" already exists on table "{table_name}".']}
        )

    def _becomes_active(self, validated_data: dict[str, Any]) -> bool:
        instance = cast(Optional[DataWarehouseExpression], self.instance)
        return not validated_data.get("deleted", instance.deleted if instance else False)

    def _scheduled_views_checked(
        self, instance: Optional[DataWarehouseExpression], validated_data: dict[str, Any]
    ) -> AbstractContextManager[None]:
        return _scheduled_views_checked(
            self.context["team_id"],
            self.context["request"].user,
            _catalog_fields(instance) if instance else None,
            _pending_catalog_fields(instance, validated_data),
        )

    def _enforce_expression_cap(self, team_id: int, instance: Optional[DataWarehouseExpression]) -> None:
        active = DataWarehouseExpression.objects.for_team(team_id).exclude(deleted=True)
        if instance is not None:
            active = active.exclude(id=instance.id)
        if active.count() >= MAX_EXPRESSIONS_PER_TEAM:
            raise serializers.ValidationError(
                f"This project has {MAX_EXPRESSIONS_PER_TEAM} saved expressions, the maximum. Delete one to add another."
            )

    def _lock_and_enforce_expression_cap(
        self, team_id: int, instance: Optional[DataWarehouseExpression], validated_data: dict[str, Any]
    ) -> None:
        """Race-safe cap check for any write that lands in the active state, including restores.

        Must run inside the write's transaction: the advisory lock serializes concurrent
        writers for the team, and the recount under it sees their committed rows.
        """
        if not self._becomes_active(validated_data):
            return
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [_EXPRESSION_CAP_LOCK_KEY, team_id])
        self._enforce_expression_cap(team_id, instance)

    def create(self, validated_data: dict[str, Any]) -> DataWarehouseExpression:
        validated_data["team_id"] = self.context["team_id"]
        validated_data["created_by"] = self.context["request"].user
        try:
            # atomic() takes a savepoint so the caught IntegrityError can't poison an
            # enclosing transaction.
            with transaction.atomic(), self._scheduled_views_checked(None, validated_data):
                self._lock_and_enforce_expression_cap(validated_data["team_id"], None, validated_data)
                return DataWarehouseExpression.objects.create(**validated_data)
        except IntegrityError:
            # The unique constraints backstop the check-then-act duplicate validation above;
            # losing that race must surface as the same 400, not a 500.
            raise self._duplicate_error(validated_data["field_name"], validated_data["table_name"])

    def update(self, instance: DataWarehouseExpression, validated_data: dict[str, Any]) -> DataWarehouseExpression:
        if not _changes_catalog(instance, validated_data):
            instance.refresh_from_db()
            return instance
        try:
            with transaction.atomic(), self._scheduled_views_checked(instance, validated_data):
                self._lock_and_enforce_expression_cap(instance.team_id, instance, validated_data)
                return super().update(instance, validated_data)
        except IntegrityError:
            raise self._duplicate_error(
                validated_data.get("field_name", instance.field_name),
                validated_data.get("table_name", instance.table_name),
            )


def _catalog_fields(instance: DataWarehouseExpression) -> dict[str, Any]:
    return {field: getattr(instance, field) for field in CATALOG_FIELDS}


def _pending_catalog_fields(
    instance: Optional[DataWarehouseExpression], validated_data: Mapping[str, Any]
) -> dict[str, Any]:
    current = _catalog_fields(instance) if instance else {"connection_id": None, "deleted": False}
    return {**current, **{field: validated_data[field] for field in CATALOG_FIELDS if field in validated_data}}


def _changes_catalog(instance: Optional[DataWarehouseExpression], validated_data: Mapping[str, Any]) -> bool:
    return instance is None or _catalog_fields(instance) != _pending_catalog_fields(instance, validated_data)


def _in_default_catalog(fields: Mapping[str, Any]) -> bool:
    return not fields["deleted"] and fields["connection_id"] is None


def _scheduled_views_checked(
    team_id: int, user: User, current: Optional[Mapping[str, Any]], pending: Mapping[str, Any]
) -> AbstractContextManager[None]:
    if current == pending:
        return nullcontext()
    if not _in_default_catalog(pending) and not (current is not None and _in_default_catalog(current)):
        return nullcontext()
    return modeling_api.checked_expression_write(team_id, user)


class DataWarehouseExpressionViewSet(TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.ModelViewSet):
    """
    Create, read, update and delete saved HogQL expressions that appear as virtual fields on tables.
    """

    scope_object = "warehouse_view"
    # `.unscoped()` avoids the fail-closed manager raising at import (no team context yet);
    # `safely_get_queryset` re-scopes every real query to the team.
    queryset = DataWarehouseExpression.objects.unscoped()
    serializer_class = DataWarehouseExpressionSerializer
    filter_backends = [filters.SearchFilter]
    search_fields = ["field_name", "table_name"]
    ordering = "-created_at"

    def safely_get_queryset(self, queryset):
        return queryset.filter(team_id=self.team_id).prefetch_related("created_by").order_by(self.ordering)

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset().exclude(deleted=True))
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return response.Response(serializer.data)

    def perform_destroy(self, instance: DataWarehouseExpression) -> None:
        current = _catalog_fields(instance)
        with (
            transaction.atomic(),
            _scheduled_views_checked(
                self.team_id, cast(User, self.request.user), current, {**current, "deleted": True}
            ),
        ):
            instance.soft_delete()
