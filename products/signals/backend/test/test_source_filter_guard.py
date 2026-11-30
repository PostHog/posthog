import json
from collections.abc import Mapping

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import ExpressionField, FieldTraverser, LazyJoin, StringDatabaseField
from posthog.hogql.functions.mapping import find_hogql_function
from posthog.hogql.printer import prepare_and_print_ast

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.workload import Workload
from posthog.models import Team

from products.signals.backend.filter_expression import FilterValidationError
from products.signals.backend.source_filter_guard import (
    MAX_PROPERTIES,
    SOURCE_FILTER_FUNCTIONS,
    BoundSourceFilters,
    SavedSourceFilters,
    SourceFilterFields,
    bind_source_filters,
    emitter_fields,
    physical_columns,
)

EMITTER_SELECT = (
    "id",
    "self AS self_url",
    "JSONExtractString(JSONExtractRaw(fields, 'status'), 'name') AS status",
    "JSONExtractRaw(fields, 'labels') AS labels",
)
FIELDS = SourceFilterFields(
    emitter_fields=emitter_fields(EMITTER_SELECT), columns=frozenset({"id", "self", "fields", "priority"})
)


def expression(text: str) -> dict[str, object]:
    return {"type": "hogql", "key": text}


def bind(*properties: dict[str, object]) -> BoundSourceFilters:
    saved = SavedSourceFilters.from_config({"properties": list(properties)})
    return bind_source_filters(saved, FIELDS, team=Team(id=1, project_id=1), source_alias="source")


class TestSavedSourceFilters(SimpleTestCase):
    def test_keeps_only_the_keys_a_filter_uses(self) -> None:
        saved = SavedSourceFilters.from_config(
            {
                "properties": [
                    {"type": "data_warehouse", "key": "status", "value": ["Open"], "label": "Status"},
                    {"type": "data_warehouse", "key": "priority", "operator": "is_set", "value": "ignored"},
                    {"type": "hogql", "key": "priority < 3", "value": None},
                ]
            }
        )

        assert saved.to_config() == {
            "properties": [
                {"type": "data_warehouse", "key": "status", "operator": "exact", "value": ["Open"]},
                {"type": "data_warehouse", "key": "priority", "operator": "is_set"},
                {"type": "hogql", "key": "priority < 3"},
            ]
        }

    @parameterized.expand(
        [
            ("not_an_object", "priority < 3", "filters_shape"),
            ("extra_key", {"properties": [expression("true")], "bytecode": []}, "filters_shape"),
            ("no_properties", {"properties": []}, "filters_shape"),
            ("too_many_properties", {"properties": [expression("true")] * (MAX_PROPERTIES + 1)}, "filters_limit"),
            ("person_property", {"properties": [{"type": "person", "key": "email", "value": "a"}]}, "property_type"),
            ("cohort_property", {"properties": [{"type": "cohort", "key": "id", "value": 1}]}, "property_type"),
            (
                "operator_that_reads_team_settings",
                {"properties": [{"type": "data_warehouse", "key": "self", "operator": "is_cleaned_path_exact"}]},
                "property_operator",
            ),
            ("missing_value", {"properties": [{"type": "data_warehouse", "key": "status"}]}, "property_value"),
            (
                "nested_value",
                {"properties": [{"type": "data_warehouse", "key": "status", "value": [{"a": 1}]}]},
                "property_value",
            ),
            ("blank_expression", {"properties": [expression("  ")]}, "property_shape"),
            ("long_expression", {"properties": [expression("1" * 4097)]}, "expression_limit"),
        ]
    )
    def test_refuses_a_value_it_cannot_store(self, _name: str, raw: object, code: str) -> None:
        with self.assertRaises(FilterValidationError) as raised:
            SavedSourceFilters.from_config(raw)

        assert raised.exception.code == code


class TestSourceFilterGuard(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "emitter_field",
                expression("status = 'Open'"),
                "ifNull(equals(JSONExtractString(JSONExtractRaw(source.fields, 'status'), 'name'), 'Open'), 0)",
            ),
            ("renamed_column", expression("self_url != ''"), "ifNull(notEquals(source.self, ''), 0)"),
            (
                "column_operator",
                {"type": "data_warehouse", "key": "priority", "operator": "lt", "value": 3},
                "ifNull(less(source.priority, 3), 0)",
            ),
            (
                "path_into_a_json_column",
                {"type": "data_warehouse", "key": "fields.status.name", "operator": "exact", "value": "Open"},
                "ifNull(equals(source.fields.status.name, 'Open'), 0)",
            ),
            (
                "path_through_a_renamed_column",
                expression("self_url.host = 'example.com'"),
                "ifNull(equals(source.self.host, 'example.com'), 0)",
            ),
            (
                "lambda_argument_that_shadows_a_column",
                expression("arrayExists(id -> id = 'bug', JSONExtractArrayRaw(labels)) AND id = '7'"),
                "ifNull(and(arrayExists(id -> equals(id, 'bug'), "
                "JSONExtractArrayRaw(JSONExtractRaw(source.fields, 'labels'))), equals(source.id, '7')), 0)",
            ),
        ]
    )
    def test_binds_names_to_the_source_table(
        self, _name: str, saved_property: dict[str, object], expected: str
    ) -> None:
        assert bind(saved_property).matches.to_hogql() == expected

    def test_requires_every_property_and_reports_what_they_read(self) -> None:
        bound = bind(expression("status = 'Open'"), {"type": "data_warehouse", "key": "priority", "operator": "is_set"})

        assert isinstance(bound.matches, ast.Call) and isinstance(bound.matches.args[0], ast.And)
        assert bound.referenced_fields == {"status", "priority"}

    @parameterized.expand(
        [
            ("subquery", "id IN (SELECT id FROM events)", "unsupported_expression"),
            ("cohort", "id IN COHORT 1", "unsupported_operator"),
            ("hogqlx_tag", "<Sparkline data={[1]} /> = 1", "unsupported_expression"),
            ("placeholder", "{team_id} = 1", "unsupported_expression"),
            ("window_function", "row_number() OVER (ORDER BY id) = 1", "unsupported_expression"),
            ("aggregate", "count() > 1", "unsupported_function"),
            ("function_that_calls_a_model", "embedText(status) = ''", "unsupported_function"),
            ("function_that_reads_a_dictionary", "convertCurrency('USD', 'EUR', priority) > 1", "unsupported_function"),
            (
                "function_that_changes_the_row_count",
                "arrayJoin(JSONExtractArrayRaw(labels)) = ''",
                "unsupported_function",
            ),
            ("function_modifier", "quantile(0.5)(priority) > 1", "unsupported_function"),
            ("join_on_the_table", "person.properties.email = 'a@example.com'", "unknown_field"),
            ("table_qualified_column", "source.id = '7'", "unknown_field"),
            ("path_into_a_computed_field", "status.name = 'Open'", "unknown_field"),
            ("not_hogql", "status =", "syntax"),
        ]
    )
    def test_refuses_an_expression_that_reads_past_its_record(self, _name: str, text: str, code: str) -> None:
        with self.assertRaises(FilterValidationError) as raised:
            bind(expression(text))

        assert raised.exception.code == code
        assert str(raised.exception).startswith("Property 1: ")

    def test_error_names_the_property_and_where_it_went_wrong(self) -> None:
        with self.assertRaises(FilterValidationError) as raised:
            bind(expression("priority < 3"), expression("status = 'Open' AND owner = 'me'"))

        assert str(raised.exception) == "Property 2: owner is not a field or column of this source."
        assert (raised.exception.start, raised.exception.end) == (20, 25)

    def test_only_stored_columns_count_as_columns(self) -> None:
        table_fields = {
            "id": StringDatabaseField(name="id"),
            "computed": ExpressionField(name="computed", expr=ast.Field(chain=["person", "id"])),
            "person": LazyJoin(resolver="persons", join_table="persons", from_field=["person_id"]),
            "person_id": FieldTraverser(chain=["person", "id"]),
        }

        assert physical_columns(table_fields) == {"id"}

    def test_every_allowed_function_exists_in_hogql(self) -> None:
        assert [name for name in SOURCE_FILTER_FUNCTIONS if find_hogql_function(name) is None] == []


class TestSourceFilterExecution(SimpleTestCase):
    def matches(self, row: Mapping[str, object], *properties: dict[str, object]) -> object:
        query = ast.SelectQuery(
            select=[bind(*properties).matches],
            select_from=ast.JoinExpr(
                alias="source",
                table=ast.SelectQuery(
                    select=[
                        ast.Alias(
                            alias=name,
                            expr=ast.Call(name="nullIf", args=[ast.Constant(value=""), ast.Constant(value="")])
                            if value is None
                            else ast.Constant(value=value),
                        )
                        for name, value in row.items()
                    ]
                ),
            ),
        )
        context = HogQLContext(
            team=Team(id=1, project_id=1),
            database=Database(),
            enable_select_queries=True,
            restricted_properties=set(),
            apply_events_retention_floor=False,
            use_new_events_schema=False,
        )
        sql, _ = prepare_and_print_ast(query, context, "clickhouse")
        return sync_execute(sql, context.values, flush=False, workload=Workload.OFFLINE)[0][0]

    @parameterized.expand(
        [
            ("emitter_field_matches", [expression("status = 'Open'")], 1),
            ("emitter_field_differs", [expression("status = 'Done'")], 0),
            (
                "operator_on_an_emitter_field",
                [{"type": "data_warehouse", "key": "status", "operator": "icontains", "value": "ope"}],
                1,
            ),
            (
                "lambda_over_a_json_array",
                [
                    expression(
                        "arrayExists(label -> JSONExtractString(label, 'name') = 'bug', JSONExtractArrayRaw(labels))"
                    )
                ],
                1,
            ),
            ("null_column_does_not_pass", [expression("priority < 3")], 0),
            ("null_column_is_not_set", [{"type": "data_warehouse", "key": "priority", "operator": "is_not_set"}], 1),
            ("one_failing_property_excludes", [expression("status = 'Open'"), expression("id = '8'")], 0),
        ]
    )
    def test_filters_decide_on_a_real_row(self, _name: str, properties: list[dict[str, object]], expected: int) -> None:
        row = {
            "id": "7",
            "self": "https://example.com/issues/7",
            "fields": json.dumps({"status": {"name": "Open"}, "labels": [{"name": "bug"}]}),
            "priority": None,
        }

        assert self.matches(row, *properties) == expected
