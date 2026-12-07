from functools import lru_cache
from typing import Literal

from posthog.test.base import BaseTest

from django.apps import apps
from django.db.models import ForeignKey, Model, UUIDField
from django.test import SimpleTestCase
from django.urls import get_resolver

from parameterized import parameterized

from posthog.hogql.base import Expr
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.lazy_join_tags import FOREIGN_KEY
from posthog.hogql.database.models import (
    DatabaseField,
    DateTimeDatabaseField,
    IntegerDatabaseField,
    LazyJoin,
    StringDatabaseField,
    StringJSONDatabaseField,
    TableNode,
)
from posthog.hogql.database.postgres_table import PostgresTable, build_function_call
from posthog.hogql.database.schema.system import SystemTables
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import create_default_modifiers_for_team

from products.access_control.backend.facade.user_access_control import RESOURCE_INHERITANCE_MAP
from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin

ALL_POSTGRES_SYSTEM_TABLES: list[tuple[str, PostgresTable]] = [
    (name, node.table) for name, node in SystemTables().children.items() if isinstance(node.table, PostgresTable)
]
_SCOPED_SYSTEM_TABLES: dict[str, PostgresTable] = {
    name: table for name, table in ALL_POSTGRES_SYSTEM_TABLES if table.access_scope is not None
}
# Tables read through a service (system.integrations) have no Postgres table, so the checks that
# resolve a Django model from `postgres_table_name` skip them.
_MODEL_BACKED_SYSTEM_TABLES: list[tuple[str, PostgresTable]] = [
    (name, table) for name, table in ALL_POSTGRES_SYSTEM_TABLES if table.postgres_table_name
]
_MODEL_BACKED_SCOPED_SYSTEM_TABLES: dict[str, PostgresTable] = {
    name: table for name, table in _MODEL_BACKED_SYSTEM_TABLES if table.access_scope is not None
}

# Facade-isolated products route data through their facade: their viewsets declare
# `queryset = None` and DTO serializers, so the object-restrictable model can't be derived
# from the viewset. Declared by db_table so product internals stay unimported here.
_FACADE_OBJECT_GRANT_TABLES: dict[str, str] = {
    "customer_analytics_account": "account",
    "posthog_action": "action",
    "customer_analytics_customertask": "customer_task",
    "dashboards_v2_board": "dashboard",
    "posthog_experiment": "experiment",
    "posthog_experimentsavedmetric": "experiment_saved_metric",
    "posthog_sessionrecordingplaylist": "session_recording_playlist",
}

# Team-level definition tables gated under an object-restrictable scope for resource-level access
# only, declared by `resource_level_access_only` on the table itself because it drives the runtime
# decision too: their rows describe shapes shared by every object of the resource, so object-level
# grants never key them.
_SCOPE_GATED_METADATA_TABLES: frozenset[str] = frozenset(
    name for name, table in _SCOPED_SYSTEM_TABLES.items() if table.resource_level_access_only
)


@lru_cache(maxsize=1)
def _object_grant_registry() -> dict[type[Model], str]:
    """Map every model that is object-restrictable to the resource (`scope_object`) its
    per-object grants are stored under. Derived from `AccessControlViewSetMixin` viewsets —
    the authoritative source of which resources can hold object-level grants. Loading the
    full URLconf forces all viewsets (including product ones) to be imported first."""
    _ = get_resolver().url_patterns

    def all_subclasses(cls: type) -> set[type]:
        subs: set[type] = set()
        sub: type
        for sub in cls.__subclasses__():
            subs.add(sub)
            subs |= all_subclasses(sub)
        return subs

    registry: dict[type[Model], str] = {}
    for viewset in all_subclasses(AccessControlViewSetMixin):
        scope = getattr(viewset, "scope_object", None)
        if not isinstance(scope, str) or scope == "INTERNAL":
            continue
        queryset = getattr(viewset, "queryset", None)
        model = queryset.model if queryset is not None else None
        if model is None:
            meta = getattr(getattr(viewset, "serializer_class", None), "Meta", None)
            model = getattr(meta, "model", None)
        if model is not None:
            registry[model] = scope
    for db_table, scope in _FACADE_OBJECT_GRANT_TABLES.items():
        registry[_model_by_pg_table()[db_table]] = scope
    return registry


@lru_cache(maxsize=1)
def _model_by_pg_table() -> dict[str, type[Model]]:
    # Skip proxy models — they share their base's db_table and would shadow the concrete model.
    mapping: dict[str, type[Model]] = {}
    for model in apps.get_models():
        if model._meta.proxy:
            continue
        mapping.setdefault(model._meta.db_table, model)
    return mapping


@lru_cache(maxsize=1)
def _object_grant_scopes() -> frozenset[str]:
    """Resources under which object-level access control grants can actually be stored,
    i.e. every `scope_object` declared by an `AccessControlViewSetMixin` viewset. Loading
    the full URLconf forces all viewsets (including product ones) to be imported and
    registered as subclasses."""
    _ = get_resolver().url_patterns

    def all_subclasses(cls: type) -> set[type]:
        subs: set[type] = set()
        sub: type
        for sub in cls.__subclasses__():
            subs.add(sub)
            subs |= all_subclasses(sub)
        return subs

    scopes: set[str] = set()
    for viewset in all_subclasses(AccessControlViewSetMixin):
        scope = getattr(viewset, "scope_object", None)
        if isinstance(scope, str) and scope != "INTERNAL":
            scopes.add(scope)
    return frozenset(scopes)


class TestPostgresTable(BaseTest):
    def _init_database(
        self,
        *,
        predicates: list[Expr] | None = None,
        extra_fields: dict[str, DatabaseField] | None = None,
        postgres_pushdown_values: dict[str, str | int | bool] | None = None,
        push_team_guard_with_predicates: bool = False,
    ) -> None:
        self.database = Database.create_for(team=self.team)

        fields = {
            "id": IntegerDatabaseField(name="id"),
            "team_id": IntegerDatabaseField(name="team_id"),
            "name": StringDatabaseField(name="name"),
        }
        if extra_fields:
            fields.update(extra_fields)

        self.database.tables.add_child(
            TableNode(
                name="postgres_table",
                table=PostgresTable(
                    name="postgres_table",
                    postgres_table_name="some_table_on_postgres",
                    **({} if predicates is None else {"predicates": predicates}),
                    **(
                        {}
                        if postgres_pushdown_values is None
                        else {"postgres_pushdown_values": postgres_pushdown_values}
                    ),
                    push_team_guard_with_predicates=push_team_guard_with_predicates,
                    fields=fields,
                ),
            )
        )

        self.context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=self.database,
            modifiers=create_default_modifiers_for_team(self.team),
        )

    def _init_database_for_joins(self, *, predicates=None, extra_fields=None, push_team_guard_with_predicates=False):
        self._init_database(
            predicates=predicates,
            extra_fields=extra_fields,
            push_team_guard_with_predicates=push_team_guard_with_predicates,
        )
        self.database.tables.add_child(
            TableNode(
                name="other_table",
                table=PostgresTable(
                    name="other_table",
                    postgres_table_name="some_other_table",
                    fields={
                        "id": IntegerDatabaseField(name="id"),
                        "team_id": IntegerDatabaseField(name="team_id"),
                        "ref_id": IntegerDatabaseField(name="ref_id"),
                    },
                ),
            )
        )

    def _select(self, query: str, dialect: Literal["hogql", "clickhouse"] = "clickhouse") -> str:
        return prepare_and_print_ast(parse_select(query), self.context, dialect=dialect)[0]

    def test_persons_model_table_resolves_to_persons_db(self):
        # In DEBUG/TEST, persons-model system tables (e.g. system.groups) build a federated
        # postgresql(...) call pointing at the persons database — sourced off-ORM from
        # PERSONS_DB_WRITER_URL — while main-DB tables resolve to the default database. The
        # persons test DB name carries the "_persons" suffix, which discriminates the two.
        persons_ctx = HogQLContext(team_id=self.team.pk)
        build_function_call("posthog_group", persons_ctx)
        assert any(str(v).endswith("_persons") for v in persons_ctx.values.values())

        default_ctx = HogQLContext(team_id=self.team.pk)
        build_function_call("posthog_dashboard", default_ctx)
        assert not any(str(v).endswith("_persons") for v in default_ctx.values.values())

    def test_select(self):
        self._init_database()
        self.assertEqual(
            self._select("SELECT * FROM postgres_table LIMIT 10", dialect="hogql"),
            "SELECT id, team_id, name FROM postgres_table LIMIT 10",
        )
        self.assertEqual(
            self._select("SELECT * FROM postgres_table LIMIT 10"),
            f"SELECT postgres_table.id AS id, postgres_table.team_id AS team_id, postgres_table.name AS name FROM (SELECT * FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) WHERE team_id = {self.team.pk}) AS postgres_table WHERE equals(postgres_table.team_id, {self.team.pk}) LIMIT 10",
        )

    def test_single_predicate(self):
        self._init_database(
            predicates=[parse_expr("created_at >= today() - interval 30 day")],
            extra_fields={"created_at": DateTimeDatabaseField(name="created_at")},
        )
        self.assertEqual(
            self._select("SELECT id FROM postgres_table LIMIT 10", dialect="hogql"),
            "SELECT id FROM postgres_table WHERE greaterOrEquals(created_at, minus(today(), toIntervalDay(30))) LIMIT 10",
        )
        self.assertEqual(
            self._select("SELECT id FROM postgres_table LIMIT 10"),
            f"SELECT postgres_table.id AS id FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) AS postgres_table WHERE and(equals(postgres_table.team_id, {self.team.pk}), greaterOrEquals(postgres_table.created_at, minus(today(), toIntervalDay(30)))) LIMIT 10",
        )

    def test_multiple_predicates(self):
        self._init_database(
            predicates=[
                parse_expr("created_at >= today() - interval 30 day"),
                parse_expr("status != 'deleted'"),
            ],
            extra_fields={
                "created_at": DateTimeDatabaseField(name="created_at"),
                "status": StringDatabaseField(name="status"),
            },
        )
        self.assertEqual(
            self._select("SELECT id FROM postgres_table LIMIT 10", dialect="hogql"),
            "SELECT id FROM postgres_table WHERE and(greaterOrEquals(created_at, minus(today(), toIntervalDay(30))), notEquals(status, 'deleted')) LIMIT 10",
        )
        self.assertEqual(
            self._select("SELECT id FROM postgres_table LIMIT 10"),
            f"SELECT postgres_table.id AS id FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) AS postgres_table WHERE and(and(equals(postgres_table.team_id, {self.team.pk}), greaterOrEquals(postgres_table.created_at, minus(today(), toIntervalDay(30)))), notEquals(postgres_table.status, %(hogql_val_5)s)) LIMIT 10",
        )

    def test_predicate_with_postgres_pushdown_value(self):
        self._init_database(
            predicates=[parse_expr("status != 'deleted'")],
            extra_fields={"status": StringDatabaseField(name="status")},
            postgres_pushdown_values={"status": "active"},
        )

        sql = self._select("SELECT id FROM postgres_table LIMIT 10")

        self.assertIn(
            f"WHERE team_id = {self.team.pk} AND status = %(hogql_val_5)s)",
            sql,
        )

    def test_predicate_keeps_team_guard_next_to_the_read_when_opted_in(self):
        self._init_database_for_joins(
            predicates=[parse_expr("status != 'deleted'")],
            extra_fields={"status": StringDatabaseField(name="status")},
            push_team_guard_with_predicates=True,
        )

        sql = self._select(
            "SELECT other_table.id FROM other_table LEFT JOIN postgres_table ON postgres_table.id = other_table.ref_id"
        )

        self.assertIn(f"WHERE team_id = {self.team.pk}) AS postgres_table", sql)

    def test_predicate_combined_with_user_where(self):
        self._init_database(
            predicates=[parse_expr("created_at >= today() - interval 30 day")],
            extra_fields={"created_at": DateTimeDatabaseField(name="created_at")},
        )
        self.assertEqual(
            self._select("SELECT id FROM postgres_table where name = 'test' LIMIT 10", dialect="hogql"),
            "SELECT id FROM postgres_table WHERE and(greaterOrEquals(created_at, minus(today(), toIntervalDay(30))), equals(name, 'test')) LIMIT 10",
        )
        self.assertEqual(
            self._select("SELECT id FROM postgres_table where name = 'test' LIMIT 10"),
            f"SELECT postgres_table.id AS id FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) AS postgres_table WHERE and(and(equals(postgres_table.team_id, {self.team.pk}), greaterOrEquals(postgres_table.created_at, minus(today(), toIntervalDay(30)))), equals(postgres_table.name, %(hogql_val_5)s)) LIMIT 10",
        )

    def test_left_join_single_predicate(self):
        self._init_database_for_joins(
            predicates=[parse_expr("created_at >= today() - interval 30 day")],
            extra_fields={"created_at": DateTimeDatabaseField(name="created_at")},
        )
        self.assertEqual(
            self._select(
                "SELECT other_table.id, postgres_table.name "
                "FROM other_table "
                "LEFT JOIN postgres_table ON other_table.ref_id = postgres_table.id "
                "LIMIT 10",
                dialect="hogql",
            ),
            "SELECT other_table.id, postgres_table.name FROM other_table LEFT JOIN postgres_table ON and(greaterOrEquals(created_at, minus(today(), toIntervalDay(30))), equals(other_table.ref_id, postgres_table.id)) LIMIT 10",
        )
        self.assertEqual(
            self._select(
                "SELECT other_table.id, postgres_table.name "
                "FROM other_table "
                "LEFT JOIN postgres_table ON other_table.ref_id = postgres_table.id "
                "LIMIT 10",
            ),
            f"SELECT other_table.id AS id, postgres_table.name AS name FROM (SELECT * FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) WHERE team_id = {self.team.pk}) AS other_table LEFT JOIN postgresql(%(hogql_val_6_sensitive)s, %(hogql_val_7_sensitive)s, %(hogql_val_5_sensitive)s, %(hogql_val_8_sensitive)s, %(hogql_val_9_sensitive)s) AS postgres_table ON and(and(equals(postgres_table.team_id, {self.team.pk}), greaterOrEquals(postgres_table.created_at, minus(today(), toIntervalDay(30)))), equals(other_table.ref_id, postgres_table.id)) WHERE equals(other_table.team_id, {self.team.pk}) LIMIT 10",
        )

    def test_left_join_multiple_predicates(self):
        self._init_database_for_joins(
            predicates=[
                parse_expr("created_at >= today() - interval 30 day"),
                parse_expr("status != 'deleted'"),
            ],
            extra_fields={
                "created_at": DateTimeDatabaseField(name="created_at"),
                "status": StringDatabaseField(name="status"),
            },
        )
        self.assertEqual(
            self._select(
                "SELECT other_table.id "
                "FROM other_table "
                "LEFT JOIN postgres_table ON other_table.ref_id = postgres_table.id "
                "LIMIT 10",
                dialect="hogql",
            ),
            "SELECT other_table.id FROM other_table LEFT JOIN postgres_table ON and(and(greaterOrEquals(created_at, minus(today(), toIntervalDay(30))), notEquals(status, 'deleted')), equals(other_table.ref_id, postgres_table.id)) LIMIT 10",
        )
        self.assertEqual(
            self._select(
                "SELECT other_table.id "
                "FROM other_table "
                "LEFT JOIN postgres_table ON other_table.ref_id = postgres_table.id "
                "LIMIT 10",
            ),
            f"SELECT other_table.id AS id FROM (SELECT * FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) WHERE team_id = {self.team.pk}) AS other_table LEFT JOIN postgresql(%(hogql_val_6_sensitive)s, %(hogql_val_7_sensitive)s, %(hogql_val_5_sensitive)s, %(hogql_val_8_sensitive)s, %(hogql_val_9_sensitive)s) AS postgres_table ON and(and(and(equals(postgres_table.team_id, {self.team.pk}), greaterOrEquals(postgres_table.created_at, minus(today(), toIntervalDay(30)))), notEquals(postgres_table.status, %(hogql_val_10)s)), equals(other_table.ref_id, postgres_table.id)) WHERE equals(other_table.team_id, {self.team.pk}) LIMIT 10",
        )

    def test_inner_join_predicate(self):
        self._init_database_for_joins(
            predicates=[parse_expr("created_at >= today() - interval 30 day")],
            extra_fields={"created_at": DateTimeDatabaseField(name="created_at")},
        )
        self.assertEqual(
            self._select(
                "SELECT other_table.id, postgres_table.name "
                "FROM other_table "
                "INNER JOIN postgres_table ON other_table.ref_id = postgres_table.id "
                "LIMIT 10",
                dialect="hogql",
            ),
            "SELECT other_table.id, postgres_table.name FROM other_table INNER JOIN postgres_table ON equals(other_table.ref_id, postgres_table.id) WHERE greaterOrEquals(created_at, minus(today(), toIntervalDay(30))) LIMIT 10",
        )
        self.assertEqual(
            self._select(
                "SELECT other_table.id, postgres_table.name "
                "FROM other_table "
                "INNER JOIN postgres_table ON other_table.ref_id = postgres_table.id "
                "LIMIT 10",
            ),
            f"SELECT other_table.id AS id, postgres_table.name AS name FROM (SELECT * FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) WHERE team_id = {self.team.pk}) AS other_table INNER JOIN postgresql(%(hogql_val_6_sensitive)s, %(hogql_val_7_sensitive)s, %(hogql_val_5_sensitive)s, %(hogql_val_8_sensitive)s, %(hogql_val_9_sensitive)s) AS postgres_table ON equals(other_table.ref_id, postgres_table.id) WHERE and(and(equals(postgres_table.team_id, {self.team.pk}), greaterOrEquals(postgres_table.created_at, minus(today(), toIntervalDay(30)))), equals(other_table.team_id, {self.team.pk})) LIMIT 10",
        )

    def test_left_join_predicate_with_user_where(self):
        self._init_database_for_joins(
            predicates=[parse_expr("created_at >= today() - interval 30 day")],
            extra_fields={"created_at": DateTimeDatabaseField(name="created_at")},
        )
        self.assertEqual(
            self._select(
                "SELECT other_table.id, postgres_table.name "
                "FROM other_table "
                "LEFT JOIN postgres_table ON other_table.ref_id = postgres_table.id "
                "WHERE other_table.ref_id > 100 "
                "LIMIT 10",
                dialect="hogql",
            ),
            "SELECT other_table.id, postgres_table.name FROM other_table LEFT JOIN postgres_table ON and(greaterOrEquals(created_at, minus(today(), toIntervalDay(30))), equals(other_table.ref_id, postgres_table.id)) WHERE greater(other_table.ref_id, 100) LIMIT 10",
        )
        self.assertEqual(
            self._select(
                "SELECT other_table.id, postgres_table.name "
                "FROM other_table "
                "LEFT JOIN postgres_table ON other_table.ref_id = postgres_table.id "
                "WHERE other_table.ref_id > 100 "
                "LIMIT 10",
            ),
            f"SELECT other_table.id AS id, postgres_table.name AS name FROM (SELECT * FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) WHERE team_id = {self.team.pk}) AS other_table LEFT JOIN postgresql(%(hogql_val_6_sensitive)s, %(hogql_val_7_sensitive)s, %(hogql_val_5_sensitive)s, %(hogql_val_8_sensitive)s, %(hogql_val_9_sensitive)s) AS postgres_table ON and(and(equals(postgres_table.team_id, {self.team.pk}), greaterOrEquals(postgres_table.created_at, minus(today(), toIntervalDay(30)))), equals(other_table.ref_id, postgres_table.id)) WHERE and(equals(other_table.team_id, {self.team.pk}), greater(other_table.ref_id, 100)) LIMIT 10",
        )

    # ClickHouse's postgresql() engine only forwards a WHERE conjunct that is a plain comparison of a
    # column with a constant, so a time filter wrapped in ifNull() or toTimeZone() reads the whole table.
    @parameterized.expand(
        [
            (
                "string_literal",
                "created_at >= toDateTime('2026-11-01 00:00:00')",
                "greaterOrEquals(postgres_table.created_at, toDateTime(%(hogql_val_5)s, %(hogql_val_6)s))",
            ),
            (
                "reversed_operands",
                "toDateTime('2026-11-01') <= created_at",
                "lessOrEquals(toDateTime(%(hogql_val_5)s, %(hogql_val_6)s), postgres_table.created_at)",
            ),
            (
                "between",
                "created_at BETWEEN toDateTime('2026-11-01') AND toDateTime('2026-11-02')",
                "postgres_table.created_at BETWEEN toDateTime(%(hogql_val_5)s, %(hogql_val_6)s) AND toDateTime(%(hogql_val_7)s, %(hogql_val_8)s)",
            ),
            (
                "not_between_string_bounds",
                "created_at NOT BETWEEN '2026-11-01' AND '2026-11-02'",
                "postgres_table.created_at NOT BETWEEN toDateTime64(%(hogql_val_5)s, 6, %(hogql_val_6)s) AND toDateTime64(%(hogql_val_7)s, 6, %(hogql_val_8)s)",
            ),
            (
                "now_minus_interval",
                "created_at >= now() - INTERVAL 1 DAY",
                "greaterOrEquals(postgres_table.created_at, toDateTime64(minus(now64(6, %(hogql_val_5)s), toIntervalDay(1)), 6, %(hogql_val_6)s))",
            ),
        ]
    )
    def test_time_filter_prints_in_pushdown_form(self, _name: str, where: str, expected_filter: str) -> None:
        self._init_database(extra_fields={"created_at": DateTimeDatabaseField(name="created_at")})
        self.assertEqual(
            self._select(f"SELECT id FROM postgres_table WHERE {where} LIMIT 10"),
            f"SELECT postgres_table.id AS id FROM (SELECT * FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) WHERE team_id = {self.team.pk}) AS postgres_table WHERE and(equals(postgres_table.team_id, {self.team.pk}), {expected_filter}) LIMIT 10",
        )

    def test_lazy_join_with_predicate(self):
        self.database = Database.create_for(team=self.team)

        pg_table = PostgresTable(
            name="postgres_table",
            postgres_table_name="some_table_on_postgres",
            predicates=[parse_expr("created_at >= today() - interval 30 day")],
            fields={
                "id": IntegerDatabaseField(name="id"),
                "team_id": IntegerDatabaseField(name="team_id"),
                "name": StringDatabaseField(name="name"),
                "created_at": DateTimeDatabaseField(name="created_at"),
            },
        )

        self.database.tables.add_child(TableNode(name="postgres_table", table=pg_table))
        self.database.tables.add_child(
            TableNode(
                name="other_table",
                table=PostgresTable(
                    name="other_table",
                    postgres_table_name="some_other_table",
                    fields={
                        "id": IntegerDatabaseField(name="id"),
                        "team_id": IntegerDatabaseField(name="team_id"),
                        "ref_id": IntegerDatabaseField(name="ref_id"),
                        "details": LazyJoin(
                            from_field=["ref_id"],
                            to_field=["id"],
                            join_table=pg_table,
                            resolver=FOREIGN_KEY,
                        ),
                    },
                ),
            )
        )

        self.context = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            database=self.database,
            modifiers=create_default_modifiers_for_team(self.team),
        )

        self.assertEqual(
            self._select("SELECT details.name FROM other_table LIMIT 10", dialect="hogql"),
            "SELECT details.name FROM other_table LIMIT 10",
        )
        self.assertEqual(
            self._select("SELECT details.name FROM other_table LIMIT 10"),
            f"SELECT other_table__details.name AS name FROM (SELECT * FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) WHERE team_id = {self.team.pk}) AS other_table LEFT JOIN (SELECT postgres_table.name AS name, postgres_table.id AS other_table__details___id FROM postgresql(%(hogql_val_6_sensitive)s, %(hogql_val_7_sensitive)s, %(hogql_val_5_sensitive)s, %(hogql_val_8_sensitive)s, %(hogql_val_9_sensitive)s) AS postgres_table WHERE and(equals(postgres_table.team_id, {self.team.pk}), greaterOrEquals(postgres_table.created_at, minus(today(), toIntervalDay(30))))) AS other_table__details ON equals(other_table.ref_id, other_table__details.other_table__details___id) WHERE equals(other_table.team_id, {self.team.pk}) LIMIT 10",
        )

    def test_predicate_with_nested_property_access(self):
        self._init_database(
            predicates=[parse_expr("properties.email != ''")],
            extra_fields={"properties": StringJSONDatabaseField(name="properties")},
        )
        self.assertEqual(
            self._select("SELECT id FROM postgres_table LIMIT 10", dialect="hogql"),
            "SELECT id FROM postgres_table WHERE notEquals(properties.email, '') LIMIT 10",
        )
        self.assertEqual(
            self._select("SELECT id FROM postgres_table LIMIT 10"),
            f"SELECT postgres_table.id AS id FROM postgresql(%(hogql_val_1_sensitive)s, %(hogql_val_2_sensitive)s, %(hogql_val_0_sensitive)s, %(hogql_val_3_sensitive)s, %(hogql_val_4_sensitive)s) AS postgres_table WHERE and(equals(postgres_table.team_id, {self.team.pk}), ifNull(notEquals(replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(postgres_table.properties, %(hogql_val_5)s), ''), 'null'), '^\"|\"$', ''), %(hogql_val_6)s), 1)) LIMIT 10",
        )


class TestPostgresTablePrimaryKey(BaseTest):
    """Validate primary_key auto-detection and access_scope constraints."""

    @parameterized.expand(_MODEL_BACKED_SCOPED_SYSTEM_TABLES.items())
    def test_tables_with_access_scope_have_single_column_pk(self, table_name, table):
        """Object-level access control requires a single-column PK to filter by."""
        assert table.primary_key is not None, (
            f"system.{table_name} has access_scope='{table.access_scope}' "
            f"but no single-column primary key (composite PK). "
            f"Object-level access control requires a single-column PK."
        )


class TestPostgresTableIdFieldType(SimpleTestCase):
    """A UUID primary key must never be declared as an integer.

    The declared type is what `system.information_schema` and the SQL editor report, and what the
    resolver keys its UUID-literal validation off — so an integer declaration on a UUID column
    misdocuments joins between system tables and swallows the friendly HogQL error for
    `WHERE id = 'not-a-uuid'`, leaving a raw ClickHouse CANNOT_PARSE_UUID instead."""

    @parameterized.expand(ALL_POSTGRES_SYSTEM_TABLES)
    def test_uuid_pk_is_not_declared_as_an_integer(self, table_name: str, table: PostgresTable) -> None:
        if not isinstance(table.fields.get("id"), IntegerDatabaseField):
            return

        model = _model_by_pg_table().get(table.postgres_table_name)
        if model is None:
            return

        pk = model._meta.pk
        self.assertNotIsInstance(
            pk,
            UUIDField,
            f"system.{table_name}.id is declared as IntegerDatabaseField, but {model.__name__}'s "
            f"primary key is a UUID column. Use UUIDDatabaseField.",
        )


class TestObjectAccessControlIdField(SimpleTestCase):
    """Every scoped system table must filter object-level denials against the correct column.

    A table whose rows ARE the access-controlled object filters its primary key (the default).
    A child table that only exposes a parent object's data must set `access_control_id_field`
    to the foreign key pointing at that parent — otherwise a member denied the parent could
    still read the child rows through HogQL. The set of object-restrictable resources is
    derived from `AccessControlViewSetMixin` viewsets, so new restrictable models or child
    tables fail this test until their `access_control_id_field` is declared correctly."""

    @parameterized.expand(_MODEL_BACKED_SYSTEM_TABLES)
    def test_access_control_id_field_targets_the_restricted_object(self, table_name, table) -> None:
        if table.access_scope is None:
            self.assertIsNone(
                table.access_control_id_field,
                f"system.{table_name} has no access_scope, so access_control_id_field is meaningless — remove it.",
            )
            return

        model = _model_by_pg_table().get(table.postgres_table_name)
        self.assertIsNotNone(model, f"could not resolve a Django model for system.{table_name}")

        scope = table.access_scope
        registry = _object_grant_registry()
        # Models whose per-object grants are stored under this table's scope.
        target_models = {m for m, s in registry.items() if s == scope}

        # This table's rows ARE the access-controlled object → filter the primary key (default).
        if model in target_models:
            self.assertIsNone(
                table.access_control_id_field,
                f"system.{table_name} is itself access-controlled under '{scope}'; it must filter its "
                f"primary key — leave access_control_id_field unset.",
            )
            return

        # The scope has no object-restrictable models → no per-object grants ever exist → the
        # guard short-circuits on an empty deny set. No id override is meaningful.
        if not target_models:
            self.assertIsNone(
                table.access_control_id_field,
                f"system.{table_name} scope '{scope}' has no object-level grants; remove access_control_id_field.",
            )
            return

        if table_name in _SCOPE_GATED_METADATA_TABLES:
            self.assertIsNone(
                table.access_control_id_field,
                f"system.{table_name} is team-level metadata under '{scope}'; object-level denies "
                f"don't apply to it — leave access_control_id_field unset.",
            )
            return

        # Child table: it must filter the FK pointing at one of the restricted parent models.
        fk_columns = sorted(
            field.attname
            for field in model._meta.get_fields()  # type: ignore[union-attr]
            if isinstance(field, ForeignKey) and field.related_model in target_models
        )
        self.assertTrue(
            fk_columns,
            f"system.{table_name} is scoped to the object-restrictable resource '{scope}' but is neither "
            f"one of its objects ({sorted(m.__name__ for m in target_models)}) nor has a foreign key to one. "
            f"It may leak access-controlled rows — add the right FK or reconsider its access_scope.",
        )
        self.assertIn(
            table.access_control_id_field,
            fk_columns,
            f"system.{table_name} is a child of '{scope}'; set access_control_id_field to the FK pointing at "
            f"its parent (one of {fk_columns}), got {table.access_control_id_field!r}.",
        )


class TestObjectAccessControlCreatorField(SimpleTestCase):
    """REST exempts an object's creator from object-level denial
    (`~Q(created_by=self._user)` in `filter_queryset_by_access_level`), and the HogQL guard
    reproduces that only for tables that declare `access_control_creator_id_field` and expose the
    column. A restrictable table that has a creator but doesn't declare it silently hides rows from
    the person who created them, so require the declaration wherever REST would honor it."""

    @parameterized.expand(sorted(_MODEL_BACKED_SCOPED_SYSTEM_TABLES))
    def test_creator_field_is_declared_and_queryable(self, table_name: str) -> None:
        table = _MODEL_BACKED_SCOPED_SYSTEM_TABLES[table_name]
        model = _model_by_pg_table().get(table.postgres_table_name)
        assert model is not None, f"could not resolve a Django model for system.{table_name}"

        registry = _object_grant_registry()
        rows_are_the_object = registry.get(model) == table.access_scope and not table.resource_level_access_only
        model_columns = {field.attname for field in model._meta.get_fields() if hasattr(field, "attname")}

        if not rows_are_the_object:
            # A child row's creator isn't the parent's, and metadata rows have no denied object at
            # all, so a declaration here would exempt the wrong person.
            self.assertIsNone(
                table.access_control_creator_id_field,
                f"system.{table_name} rows are not the access-controlled object; a creator exemption "
                f"would apply to the wrong person — remove access_control_creator_id_field.",
            )
            return

        if "created_by_id" not in model_columns:
            self.assertIsNone(
                table.access_control_creator_id_field,
                f"system.{table_name}'s model has no creator; remove access_control_creator_id_field.",
            )
            return

        self.assertEqual(
            table.access_control_creator_id_field,
            "created_by_id",
            f"system.{table_name} is object-restrictable under '{table.access_scope}' and its rows have a "
            f"creator, so REST keeps them visible to that creator. Set "
            f'access_control_creator_id_field="created_by_id" so HogQL does too.',
        )
        self.assertIn(
            "created_by_id",
            table.fields,
            f"system.{table_name} declares a creator exemption, but the guard can only reference an "
            f"exposed field — add created_by_id to its fields.",
        )


class TestSystemTableAccessScope(SimpleTestCase):
    """A system table's `access_scope` must be the concrete resource under which object-level
    access control grants are stored — never a pure umbrella parent.

    Resource-level gating resolves an umbrella via RESOURCE_INHERITANCE_MAP, but object-level
    deny lookups key directly off `access_scope` (`blocked_resource_ids_by_scope[access_scope]`).
    If a table were scoped to an umbrella, those lookups would silently miss every grant stored
    on the umbrella's children, leaking access-controlled objects through HogQL."""

    @parameterized.expand(sorted(_SCOPED_SYSTEM_TABLES))
    def test_access_scope_is_not_a_pure_umbrella(self, table_name: str) -> None:
        access_scope = _SCOPED_SYSTEM_TABLES[table_name].access_scope

        # A pure umbrella is a parent in the inheritance map that is never itself a
        # `scope_object`, while a child is — so object grants live on its children, not on it.
        # A parent whose children store no object grants either (`task` for `inbox`) has none to miss.
        grant_scopes = _object_grant_scopes()
        pure_umbrellas = {
            parent
            for child, parent in RESOURCE_INHERITANCE_MAP.items()
            if parent not in grant_scopes and child in grant_scopes
        }

        if access_scope in pure_umbrellas:
            children = sorted(child for child, parent in RESOURCE_INHERITANCE_MAP.items() if parent == access_scope)
            self.fail(
                f"system.{table_name} has access_scope='{access_scope}', a pure umbrella resource "
                f"that never stores object-level grants (they live on its children: "
                f"{', '.join(children)}). Set access_scope to the concrete child resource this "
                f"table's rows represent — resource-level gating still resolves the umbrella via "
                f"RESOURCE_INHERITANCE_MAP."
            )
