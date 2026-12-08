from datetime import UTC, date, datetime
from decimal import Decimal
from ipaddress import IPv4Address
from typing import Any
from uuid import UUID

from django.test import SimpleTestCase

import pytz
import orjson
from parameterized import parameterized
from pydantic import BaseModel, ValidationError

from posthog.schema import (
    HogQLFilters,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    HogQLVariable,
    PersonsOnEventsMode,
    SessionPropertyFilter,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings, HogQLQuerySettings, LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_select
from posthog.hogql.property_access_types import RestrictedProperty

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.workload import Workload
from posthog.hogql_client.contract import ExecuteContext, ExecuteRequest, response_from_json, response_to_json


def _fields_set(request: ExecuteRequest) -> dict[str, set[str]]:
    passed = {name: getattr(request, name) for name in request.model_fields_set}
    return {"": set(passed)} | {
        name: value.model_fields_set for name, value in passed.items() if isinstance(value, BaseModel)
    }


class TestExecuteRequest(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "select_tree_and_placeholder",
                {
                    "query": parse_select("select event from events where timestamp > {since}"),
                    "placeholders": {"since": ast.Constant(value=datetime(2026, 1, 2, tzinfo=UTC))},
                },
            ),
            ("union_tree", {"query": parse_select("select 1 union all select 2")}),
            (
                "filter_whose_type_is_a_default",
                {
                    "filters": HogQLFilters(
                        properties=[SessionPropertyFilter(key="$entry_current_url", operator="exact", value="/")]
                    )
                },
            ),
            ("setting_that_clears_a_default", {"settings": HogQLGlobalSettings(max_execution_time=None)}),
            ("filters_with_nothing_set", {"filters": HogQLFilters()}),
            (
                "modifiers",
                {
                    "modifiers": HogQLQueryModifiers(
                        personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
                    )
                },
            ),
            ("variables", {"variables": {"limit": HogQLVariable(code_name="limit", variableId="1", value=5)}}),
            (
                "enums_and_direct_connection",
                {
                    "workload": Workload.OFFLINE,
                    "ch_user": ClickHouseUser.API,
                    "limit_context": LimitContext.EXPORT,
                    "connection_id": "source",
                    "send_raw_query": True,
                },
            ),
            ("none_passed_on_purpose", {"limit_context": None, "pretty": None}),
            (
                "context",
                {
                    "context": HogQLContext(
                        restricted_properties={RestrictedProperty(name="email", property_type=2)},
                        property_type_overrides={"plan": "String"},
                        globals={"plans": ["free", 1]},
                        limit_top_select=False,
                        bypass_warehouse_access_control=True,
                        modifiers=HogQLQueryModifiers(debug=True),
                    )
                },
            ),
        ]
    )
    def test_request_survives_json(self, _name: str, arguments: dict[str, Any]) -> None:
        sent = ExecuteRequest.from_call(**{"query": "select 1", **arguments})

        read = ExecuteRequest.model_validate_json(sent.to_json())

        assert read == sent
        assert _fields_set(read) == _fields_set(sent)

    @parameterized.expand(
        [
            ("nothing_else_passed", {}, {}),
            ("prebuilt_database", {"context": HogQLContext(database=Database())}, {"context": {}}),
            (
                "context_an_earlier_query_wrote_to",
                {"context": HogQLContext(values={"hogql_val_0": "x"}, referenced_saved_query_ids={"view"})},
                {"context": {}},
            ),
        ]
    )
    def test_sends_only_what_the_service_cannot_derive(
        self, _name: str, arguments: dict[str, Any], also_sent: dict[str, Any]
    ) -> None:
        sent = orjson.loads(ExecuteRequest.from_call("select 1", **arguments).to_json())

        assert sent == {"query": "select 1", **also_sent}

    @parameterized.expand(
        [
            ("argument_with_no_wire_form", {"resolver_factory": object()}),
            ("context_field_with_no_wire_form", {"context": HogQLContext(output_format="JSONEachRow")}),
            ("settings_of_another_class", {"settings": HogQLQuerySettings()}),
            ("context_global_that_json_would_change", {"context": HogQLContext(globals={"since": (2026, 1)})}),
            (
                "context_global_that_json_cannot_hold",
                {"context": HogQLContext(globals={"since": datetime(2026, 1, 2, tzinfo=UTC)})},
            ),
        ]
    )
    def test_refuses_what_cannot_cross(self, _name: str, arguments: dict[str, Any]) -> None:
        with self.assertRaises(ValidationError):
            ExecuteRequest.from_call("select 1", **arguments)

    def test_service_rebuilds_the_context_from_the_fields_that_crossed(self) -> None:
        restricted = {RestrictedProperty(name="email", property_type=2)}

        rebuilt = ExecuteContext(restricted_properties=restricted, limit_top_select=False).to_context(
            team_id=1, user=None
        )

        assert (rebuilt.team_id, rebuilt.restricted_properties, rebuilt.limit_top_select) == (1, restricted, False)
        assert rebuilt.apply_events_retention_floor is True


_NEW_YORK = pytz.timezone("America/New_York")
_AN_ID = UUID("00000000-0000-0000-0000-000000000001")


class TestExecuteResponse(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "datetime_in_a_named_zone",
                "DateTime64(6, 'America/New_York')",
                _NEW_YORK.localize(datetime(2026, 7, 2, 3, 4, 5, 123456)),
            ),
            ("datetime_in_utc", "DateTime('UTC')", datetime(2026, 1, 2, 3, 4, 5, tzinfo=pytz.UTC)),
            ("datetime_without_a_zone", "DateTime", datetime(2026, 1, 2, 3, 4, 5)),
            ("null_in_a_nullable_datetime", "Nullable(DateTime64(6, 'UTC'))", None),
            ("date", "Date", date(2026, 1, 2)),
            ("uuid", "UUID", _AN_ID),
            ("decimal", "Decimal(18, 4)", Decimal("1.2500")),
            ("largest_unsigned_64_bit_integer", "UInt64", 2**64 - 1),
            ("integer_wider_than_64_bits", "Int128", -(2**100)),
            ("floats_json_has_no_number_for", "Array(Float64)", [float("nan"), float("inf"), float("-inf"), 1.5]),
            ("array_of_tuples", "Array(Tuple(UInt8, String))", [(1, "a"), (2, "b")]),
            (
                "tuple_of_values_that_need_restoring",
                "Tuple(id UUID, seen Array(Nullable(DateTime('UTC'))))",
                (_AN_ID, [datetime(2026, 1, 2, tzinfo=pytz.UTC), None]),
            ),
            ("map_with_keys_that_are_not_text", "Map(Date, Array(UInt8))", {date(2026, 1, 2): [1]}),
            ("map_with_text_keys", "Map(LowCardinality(String), Decimal(18, 2))", {"price": Decimal("1.10")}),
            (
                "simple_aggregate_of_datetimes",
                "SimpleAggregateFunction(min, DateTime64(6, 'UTC'))",
                datetime(2026, 1, 2, 3, 4, 5, tzinfo=pytz.UTC),
            ),
            ("text_that_is_not_utf8", "String", b"\xff"),
            (
                "text_that_is_not_utf8_inside_other_values",
                "Tuple(Array(Nullable(String)), Map(String, FixedString(1)))",
                (["a", b"\xff", None], {"k": b"\xfe"}),
            ),
        ]
    )
    def test_rows_survive_json(self, _name: str, column_type: str, value: Any) -> None:
        sent = HogQLQueryResponse(
            results=[(value, "first"), (value, "second")], types=[("v", column_type), ("n", "String")]
        )

        read = response_from_json(response_to_json(sent))

        assert repr(read.results) == repr(sent.results)
        assert repr(read.types) == repr(sent.types)

    @parameterized.expand([("column_types_never_set", None), ("no_columns", [])])
    def test_response_without_rows_survives_json(self, _name: str, types: list | None) -> None:
        sent = HogQLQueryResponse(results=[], types=types, error="Unknown table", hasMore=False)

        read = response_from_json(response_to_json(sent))

        assert read == sent
        assert read.model_fields_set == sent.model_fields_set

    @parameterized.expand(
        [
            ("map_key_that_is_not_utf8", [({b"\xff": 1},)], [("v", "Map(String, UInt8)")]),
            ("type_with_no_wire_form", [(IPv4Address("1.2.3.4"),)], [("v", "IPv4")]),
            ("rows_without_column_types", [(1,)], None),
            ("rows_of_different_widths", [(1, 2), (1,)], [("a", "UInt8"), ("b", "UInt8")]),
        ]
    )
    def test_refuses_rows_json_would_change(self, _name: str, rows: list, types: list | None) -> None:
        with self.assertRaises((TypeError, ValueError)):
            response_to_json(HogQLQueryResponse(results=rows, types=types))
