import re
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_flag_evaluations,
    _create_person,
    also_test_with_different_timezones,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)

from django.conf import settings

from parameterized import parameterized

from posthog.schema import (
    CachedEventsQueryResponse,
    EventMetadataPropertyFilter,
    EventPropertyFilter,
    EventsQuery,
    EventsQueryActionStep,
    FilterLogicalOperator,
    GroupPropertyFilter,
    HogQLPropertyFilter,
    HogQLQueryModifiers,
    PersonPropertyFilter,
    PersonsOnEventsMode,
    PropertyGroupFilter,
    PropertyGroupFilterValue,
    PropertyOperator,
)

from posthog.hogql import ast
from posthog.hogql.ast import CompareOperationOp
from posthog.hogql.database.database import Database
from posthog.hogql.database.request_scope import SharedDatabases, sharing_databases

from posthog.clickhouse.client import sync_execute
from posthog.date_util import start_of_day
from posthog.hogql_queries.events_query_runner import EventsQueryRunner
from posthog.models import Element, Organization, OrganizationMembership, Team
from posthog.models.event.util import events_only_in_active_schema
from posthog.models.flag_evaluations.sql import FLAG_EVALUATIONS_RETENTION_DAYS
from posthog.models.group.util import create_group
from posthog.models.instance_setting import override_instance_config
from posthog.models.person.util import get_person_by_distinct_id
from posthog.test.persons import create_group_type_mapping

from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.property_access_control import PropertyAccessLevel
from products.event_definitions.backend.models import PropertyDefinition
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig

EVENTS_FLAG_KEY = "flag-written-to-events"
FLAG_EVALUATIONS_FLAG_KEY = "flag-written-to-flag-evaluations"
FLAG_EVALUATIONS_DISTINCT_ID = "flag-evaluations-user"
FLAG_EVALUATIONS_EMAIL = "flag-user@example.com"
FLAG_EVALUATIONS_GROUP_KEY = "flag-org"
FLAG_CALL_TIMESTAMP = datetime(2020, 1, 11, 12, 0, 1, tzinfo=UTC)
FLAG_KEY_MATCHER = PropertyGroupFilterValue(
    type=FilterLogicalOperator.AND_,
    values=[
        EventPropertyFilter(key="$feature_flag", value=FLAG_EVALUATIONS_FLAG_KEY, operator=PropertyOperator.EXACT),
        HogQLPropertyFilter(key="event = '$feature_flag_called'"),
    ],
)
PERSON_EMAIL_MATCHER = PropertyGroupFilterValue(
    type=FilterLogicalOperator.AND_,
    values=[PersonPropertyFilter(key="email", value=FLAG_EVALUATIONS_EMAIL, operator=PropertyOperator.EXACT)],
)
FLAG_EVALUATIONS_PERSONS_JOIN = re.compile(r"\bAS\s+flag_evaluations__person\s+ON\b")


class TestEventsQueryRunner(ClickhouseTestMixin, APIBaseTest):
    maxDiff = None

    def _create_events(self, data: list[tuple], event="$pageview"):
        person_result = []
        distinct_ids_handled = set()
        for row in data:
            distinct_id, timestamp, event_properties = row[0], row[1], row[2]
            # Optional 4th element pins the event uuid so cursor-pagination SQL stays deterministic.
            event_uuid = row[3] if len(row) > 3 else None
            with time_machine.travel(timestamp, tick=False):
                if distinct_id not in distinct_ids_handled:
                    person_result.append(
                        _create_person(
                            team_id=self.team.pk,
                            distinct_ids=[distinct_id],
                            properties={
                                "name": distinct_id,
                            },
                        )
                    )
                    distinct_ids_handled.add(distinct_id)
                create_kwargs: dict[str, Any] = {
                    "team": self.team,
                    "event": event,
                    "distinct_id": distinct_id,
                    "timestamp": timestamp,
                    "properties": event_properties,
                }
                if event_uuid is not None:
                    create_kwargs["event_uuid"] = event_uuid
                _create_event(**create_kwargs)
        return person_result

    def _create_boolean_field_test_events(self):
        self._create_events(
            data=[
                (
                    "p_true",
                    "2020-01-11T12:00:01Z",
                    {"boolean_field": True},
                ),
                (
                    "p_false",
                    "2020-01-11T12:00:02Z",
                    {"boolean_field": False},
                ),
                (
                    "p_notset",
                    "2020-01-11T12:00:04Z",
                    {},
                ),
                (
                    "p_null",
                    "2020-01-11T12:00:04Z",
                    {"boolean_field": None},
                ),
            ]
        )

    def _run_boolean_field_query(self, filter: EventPropertyFilter):
        with time_machine.travel("2020-01-11T12:01:00", tick=False):
            query = EventsQuery(
                after="-24h",
                event="$pageview",
                kind="EventsQuery",
                orderBy=["timestamp ASC"],
                select=["*"],
                properties=[filter],
            )

            runner = EventsQueryRunner(query=query, team=self.team)
            response = runner.run()
            assert isinstance(response, CachedEventsQueryResponse)
            results = response.results
            return results

    @events_only_in_active_schema()
    def test_is_not_set_boolean(self):
        # see https://github.com/PostHog/posthog/issues/18030
        self._create_boolean_field_test_events()
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertEqual(
                sync_execute("SELECT count() FROM events WHERE team_id = %(team_id)s", {"team_id": self.team.pk}),
                [(0,)],
            )
        results = self._run_boolean_field_query(
            EventPropertyFilter(
                type="event",
                key="boolean_field",
                operator=PropertyOperator.IS_NOT_SET,
                value=PropertyOperator.IS_NOT_SET,
            )
        )

        self.assertEqual({"p_notset", "p_null"}, {row[0]["distinct_id"] for row in results})

    @events_only_in_active_schema()
    def test_is_set_boolean(self):
        self._create_boolean_field_test_events()
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertEqual(
                sync_execute("SELECT count() FROM events WHERE team_id = %(team_id)s", {"team_id": self.team.pk}),
                [(0,)],
            )

        results = self._run_boolean_field_query(
            EventPropertyFilter(
                type="event",
                key="boolean_field",
                operator=PropertyOperator.IS_SET,
                value=PropertyOperator.IS_SET,
            )
        )

        self.assertEqual({"p_true", "p_false"}, {row[0]["distinct_id"] for row in results})

    def test_star_select_tolerates_non_string_session_id(self):
        # Malformed SDK payloads can send $session_id as a dict/list/number. The session-recording
        # batch check used to `set.add(session_id)` it, raising `TypeError: unhashable type` and 500ing
        # the whole explore query. A valid string session must still be processed; bad ones are skipped.
        self._create_events(
            data=[
                ("good", "2020-01-11T12:00:01Z", {"$session_id": "0190-good-session"}),
                ("dict", "2020-01-11T12:00:02Z", {"$session_id": {"bytes": {"0": 1}}}),
                ("list", "2020-01-11T12:00:03Z", {"$session_id": [1, 2, 3]}),
                ("int", "2020-01-11T12:00:04Z", {"$session_id": 12345}),
            ]
        )
        flush_persons_and_events()

        with time_machine.travel("2020-01-11T12:01:00", tick=False):
            query = EventsQuery(kind="EventsQuery", after="-24h", orderBy=["timestamp ASC"], select=["*"])
            response = EventsQueryRunner(query=query, team=self.team).run()

        assert isinstance(response, CachedEventsQueryResponse)
        by_distinct_id = {row[0]["distinct_id"]: row[0]["properties"] for row in response.results}
        assert set(by_distinct_id) == {"good", "dict", "list", "int"}
        # String session id is checked for a recording (none exists, so False); non-string ones are skipped.
        assert by_distinct_id["good"]["$has_recording"] is False
        for distinct_id in ("dict", "list"):
            assert "$has_recording" not in by_distinct_id[distinct_id]
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            # The native table declares `$session_id` as a string, so a number comes back as its text.
            assert by_distinct_id["int"]["$session_id"] == "12345"
            assert by_distinct_id["int"]["$has_recording"] is False
        else:
            assert "$has_recording" not in by_distinct_id["int"]

    def test_person_id_expands_to_distinct_ids(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id1", "id2"],
        )
        flush_persons_and_events()
        person = get_person_by_distinct_id(self.team.pk, "id1")
        assert person is not None
        query = EventsQuery(kind="EventsQuery", select=["*"], personId=str(person.pk), orderBy=[])

        # matching team
        query_ast = EventsQueryRunner(query=query, team=self.team).to_query()
        where_expr = cast(ast.CompareOperation, cast(ast.And, query_ast.where).exprs[0])
        right_expr = cast(ast.Tuple, where_expr.right)
        self.assertEqual(
            [cast(ast.Constant, cast(ast.Call, x).args[0]).value for x in right_expr.exprs], ["id1", "id2"]
        )

        # another team
        another_team = Team.objects.create(organization=Organization.objects.create())
        query_ast = EventsQueryRunner(query=query, team=another_team).to_query()
        where_expr = cast(ast.CompareOperation, cast(ast.And, query_ast.where).exprs[0])
        right_expr = cast(ast.Tuple, where_expr.right)
        self.assertEqual(right_expr.exprs, [])

    def test_test_account_filters(self):
        self.team.test_account_filters = [
            {
                "key": "email",
                "type": "person",
                "value": "posthog.com",
                "operator": "not_icontains",
            }
        ]
        self.team.save()
        query = EventsQuery(kind="EventsQuery", select=["*"], filterTestAccounts=True, orderBy=[])
        query_ast = EventsQueryRunner(query=query, team=self.team).to_query()
        where_expr = cast(ast.CompareOperation, cast(ast.And, query_ast.where).exprs[0])
        right_expr = cast(ast.Constant, where_expr.right)
        self.assertEqual(right_expr.value, "%posthog.com%")
        self.assertEqual(where_expr.op, CompareOperationOp.NotILike)

    def test_big_int(self):
        BIG_INT = 2**159 - 24
        self._create_events(
            data=[
                (
                    "p_null",
                    "2020-01-11T12:00:04Z",
                    {"boolean_field": None, "bigInt": BIG_INT},
                ),
            ]
        )

        flush_persons_and_events()

        with time_machine.travel("2020-01-11T12:01:00", tick=False):
            query = EventsQuery(
                after="-24h",
                event="$pageview",
                kind="EventsQuery",
                orderBy=["timestamp ASC"],
                select=["*"],
            )

            runner = EventsQueryRunner(query=query, team=self.team)
            response = runner.run()
            assert isinstance(response, CachedEventsQueryResponse)
            assert response.results[0][0]["properties"]["bigInt"] == float(BIG_INT)

    def test_escaped_single_quotes_in_where_clause(self):
        SINGLE_QUOTE = "I'm a string with a ' in it"
        DOUBLE_QUOTE = 'I"m a string with a " in it'
        self._create_events(
            data=[
                (
                    "p_null",
                    "2020-01-11T12:00:04Z",
                    {"boolean_field": None, "arr_field": [SINGLE_QUOTE]},
                ),
                (
                    "p_one",
                    "2020-01-11T12:00:14Z",
                    {"boolean_field": None, "arr_field": [DOUBLE_QUOTE]},
                ),
            ]
        )

        flush_persons_and_events()

        with time_machine.travel("2020-01-11T12:01:00", tick=False):
            query = EventsQuery(
                after="-24h",
                event="$pageview",
                kind="EventsQuery",
                where=[
                    "has(JSONExtract(ifNull(properties.arr_field,'[]'),'Array(String)'), 'I\\'m a string with a \\' in it')"
                ],
                orderBy=["timestamp ASC"],
                select=["*"],
            )

            runner = EventsQueryRunner(query=query, team=self.team)
            response = runner.run()
            assert isinstance(response, CachedEventsQueryResponse)
            assert len(response.results) == 1
            assert response.results[0][0]["properties"]["arr_field"] == [SINGLE_QUOTE]

            query = EventsQuery(
                after="-24h",
                event="$pageview",
                kind="EventsQuery",
                where=[
                    "has(JSONExtract(ifNull(properties.arr_field,'[]'),'Array(String)'), 'I\"m a string with a \" in it')"
                ],
                orderBy=["timestamp ASC"],
                select=["*"],
            )

            runner = EventsQueryRunner(query=query, team=self.team)
            response = runner.run()
            assert isinstance(response, CachedEventsQueryResponse)
            assert len(response.results) == 1
            assert response.results[0][0]["properties"]["arr_field"] == [DOUBLE_QUOTE]

    @also_test_with_different_timezones
    @snapshot_clickhouse_queries
    def test_absolute_date_range(self):
        self._create_events(
            data=[
                (  # Event two hours BEFORE THE START of the day
                    "p17",
                    "2020-01-11T22:00:00",
                    {},
                ),
                (  # Event one hour after the start of the day
                    "p2",
                    "2020-01-12T01:00:00",
                    {},
                ),
                (  # Event right in the middle of the day
                    "p3",
                    "2020-01-12T12:00:00",
                    {},
                ),
                (  # Event one hour before the end of the day
                    "p1",
                    "2020-01-12T23:00:00",
                    {},
                ),
                (  # Event two hours AFTER THE END of the day
                    "p3",
                    "2020-01-13T02:00:00",
                    {},
                ),
            ]
        )

        flush_persons_and_events()

        query = EventsQuery(
            after="2020-01-12",
            before="2020-01-12T23:59:59",
            event="$pageview",
            kind="EventsQuery",
            orderBy=["timestamp ASC"],
            select=["*"],
        )

        runner = EventsQueryRunner(query=query, team=self.team)

        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        assert [row[0]["timestamp"] for row in response.results] == [
            datetime(2020, 1, 12, 1, 0, 0, tzinfo=self.team.timezone_info),
            datetime(2020, 1, 12, 12, 0, 0, tzinfo=self.team.timezone_info),
            datetime(2020, 1, 12, 23, 0, 0, tzinfo=self.team.timezone_info),
        ]

    def test_event_metadata_filter(self):
        self._create_events(
            data=[
                (
                    "p17",
                    "2020-01-11T22:00:00",
                    {},
                ),
                (
                    "p2",
                    "2020-01-12T01:00:00",
                    {},
                ),
                (
                    "p3",
                    "2020-01-12T12:00:00",
                    {},
                ),
                (
                    "p1",
                    "2020-01-12T23:00:00",
                    {},
                ),
                (
                    "p3",
                    "2020-01-13T02:00:00",
                    {},
                ),
            ]
        )

        flush_persons_and_events()

        with time_machine.travel("2020-01-11T12:01:00", tick=False):
            query = EventsQuery(
                after="2020-01-11",
                before="2020-01-15",
                event="$pageview",
                kind="EventsQuery",
                orderBy=["timestamp ASC"],
                select=["*"],
                properties=[
                    EventMetadataPropertyFilter(
                        type="event_metadata", operator="exact", key="distinct_id", value=["p3"]
                    )
                ],
            )

            runner = EventsQueryRunner(query=query, team=self.team)

            response = runner.run()
            assert isinstance(response, CachedEventsQueryResponse)
            assert [row[0]["timestamp"] for row in response.results] == [
                datetime(2020, 1, 12, 12, 0, 0, tzinfo=self.team.timezone_info),
                datetime(2020, 1, 13, 2, 0, 0, tzinfo=self.team.timezone_info),
            ]

    @snapshot_clickhouse_queries
    @time_machine.travel("2021-01-21", tick=False)
    def test_element_chain_property_filter(self):
        # Create an event with 'div' in elements_chain
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="test_user",
            properties={"attr": "has div"},
            elements=[
                Element(
                    tag_name="a",
                    href="/test-url",
                    attr_class=["link"],
                    text="Click me",
                    attributes={},
                    nth_child=1,
                    nth_of_type=0,
                ),
                Element(
                    tag_name="div",
                    attr_class=["container"],
                    attr_id="main-container",
                    nth_child=0,
                    nth_of_type=0,
                ),
                Element(
                    tag_name="button",
                    attr_class=["btn", "btn-primary"],
                    text="Submit",
                    nth_child=0,
                    nth_of_type=0,
                ),
            ],
        )

        # Create an event without elements_chain
        _create_event(
            event="$autocapture",
            team=self.team,
            distinct_id="test_user",
            properties={"attr": "no div"},
            elements=[
                Element(
                    tag_name="a",
                    href="/test-url",
                    attr_class=["link"],
                    text="Click me",
                    attributes={},
                    nth_child=1,
                    nth_of_type=0,
                ),
                Element(
                    tag_name="button",
                    attr_class=["btn", "btn-primary"],
                    text="Submit",
                    nth_child=0,
                    nth_of_type=0,
                ),
            ],
        )

        # Filter for events with a specific element text in the elements chain with $elements_chain not_icontains
        query = EventsQuery(
            after="-24h",
            event="$autocapture",
            kind="EventsQuery",
            orderBy=["timestamp ASC"],
            select=["*"],
            properties=[
                EventPropertyFilter(
                    key="$elements_chain",
                    value="div",
                    operator=PropertyOperator.NOT_ICONTAINS,
                    type="event",
                )
            ],
        )

        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0][0]["properties"]["attr"], "no div")

    @snapshot_clickhouse_queries
    @time_machine.travel("2021-01-21", tick=False)
    def test_presorted_events_table(self):
        self._create_events(
            data=[
                (
                    "p1",
                    "2020-01-20T12:00:04Z",
                    {"some_prop": "a"},
                ),
                (
                    "p2",
                    "2020-01-20T12:00:14Z",
                    {"some_prop": "b"},
                ),
            ]
        )
        self._create_events(
            data=[
                (
                    "p3",
                    "2020-01-20T12:00:04Z",
                    {"some_prop": "a"},
                ),
            ],
            event="$pageleave",
        )
        flush_persons_and_events()
        query = EventsQuery(
            after="-7d",
            event="$pageview",
            kind="EventsQuery",
            orderBy=["timestamp ASC"],
            select=["*"],
            properties=[
                EventPropertyFilter(
                    key="some_prop",
                    value="a",
                    operator=PropertyOperator.EXACT,
                    type="event",
                )
            ],
        )

        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)

    @snapshot_clickhouse_queries
    @time_machine.travel("2021-01-21", tick=False)
    def test_presorted_events_table_order_by_event(self):
        """Test presorted optimization when ordering by event column."""
        self._create_events(data=[("p2", "2021-01-20T12:00:14Z", {})], event="beta_event")
        self._create_events(data=[("p3", "2021-01-20T12:00:24Z", {})], event="gamma_event")
        self._create_events(data=[("p1", "2021-01-20T12:00:04Z", {})], event="alpha_event")
        flush_persons_and_events()

        query = EventsQuery(
            after="-7d",
            kind="EventsQuery",
            orderBy=["event ASC"],
            select=["*"],
            offset=0,
        )

        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert len(response.results) == 3
        # Alphabetical order: alpha < beta < gamma (different from creation order)
        assert response.results[0][0]["distinct_id"] == "p1"
        assert response.results[1][0]["distinct_id"] == "p2"
        assert response.results[2][0]["distinct_id"] == "p3"

    @snapshot_clickhouse_queries
    @time_machine.travel("2021-01-21", tick=False)
    def test_presorted_events_table_order_by_property(self):
        """Test presorted optimization when ordering by property."""
        self._create_events(
            data=[
                ("p2", "2021-01-20T12:00:14Z", {"priority": "medium"}),
                ("p3", "2021-01-20T12:00:24Z", {"priority": "urgent"}),
                ("p1", "2021-01-20T12:00:04Z", {"priority": "low"}),
            ]
        )
        flush_persons_and_events()

        query = EventsQuery(
            after="-7d",
            event="$pageview",
            kind="EventsQuery",
            orderBy=["properties.priority ASC"],
            select=["*"],
            offset=0,
        )

        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert len(response.results) == 3
        # Alphabetical order: low < medium < urgent (different from creation order)
        assert response.results[0][0]["distinct_id"] == "p1"
        assert response.results[1][0]["distinct_id"] == "p2"
        assert response.results[2][0]["distinct_id"] == "p3"

    @snapshot_clickhouse_queries
    @time_machine.travel("2021-01-21", tick=False)
    def test_presorted_events_table_multiple_order_by(self):
        """Test presorted optimization with multiple ORDER BY clauses."""
        self._create_events(
            data=[
                ("p2", "2021-01-20T12:00:14Z", {}),
                ("p1", "2021-01-20T12:00:04Z", {}),
                ("p3", "2021-01-20T12:00:24Z", {}),
            ]
        )
        flush_persons_and_events()

        query = EventsQuery(
            after="-7d",
            event="$pageview",
            kind="EventsQuery",
            orderBy=["timestamp DESC", "event ASC"],
            select=["*"],
            offset=0,
        )

        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert len(response.results) == 3
        # timestamp DESC: p3 (12:00:24) > p2 (12:00:14) > p1 (12:00:04)
        assert response.results[0][0]["distinct_id"] == "p3"
        assert response.results[1][0]["distinct_id"] == "p2"
        assert response.results[2][0]["distinct_id"] == "p1"

    def test_select_person_column(self):
        self._create_events(
            [
                ("id3", "2020-01-11T12:00:01Z", {"some": "thing"}),
                ("id4", "2020-01-11T12:00:02Z", {"some": "other"}),
            ]
        )
        flush_persons_and_events()

        query = EventsQuery(
            kind="EventsQuery",
            select=["person"],
            orderBy=["timestamp ASC"],
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        # Should return two rows, each with a person dict
        for row in response.results:
            person = row[0]
            assert isinstance(person, dict)
            assert person["properties"]["foo"] == "bar"
            assert person["distinct_id"] in ["id1", "id2"]
            assert "uuid" in person
            assert "created_at" in person

    def test_person_display_name_field(self):
        # Default: no custom display name properties
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id_email", "id_anon"],
            properties={"email": "user@email.com", "name": "Test User"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_email",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_anon",
            properties={},
        )
        flush_persons_and_events()

        query = EventsQuery(
            kind="EventsQuery",
            select=["event", "person_display_name -- Person"],
            orderBy=["timestamp ASC"],
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        # Should use default display name property (email)
        display_names = [row[1]["display_name"] for row in response.results]
        assert set(display_names) == {"user@email.com"}

    def test_person_display_name_field_2(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id_email", "id_anon"],
            properties={"email": "user@email.com", "name": "Test User"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_email",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_anon",
            properties={},
        )
        flush_persons_and_events()

        # Now set custom person_display_name_properties on team
        self.team.person_display_name_properties = ["name"]
        self.team.save()
        self.team.refresh_from_db()
        query = EventsQuery(
            kind="EventsQuery",
            select=["event", "person_display_name -- Person"],
            orderBy=["timestamp ASC"],
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        display_names = [row[1]["display_name"] for row in response.results]
        assert set(display_names) == {"Test User"}

    def test_person_display_name_field_fallback(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id_email", "id_anon"],
            properties={"email": "user@email.com", "name": "Test User"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_email",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_anon",
            properties={},
        )
        flush_persons_and_events()

        # If property is missing, fallback to distinct_id
        self.team.person_display_name_properties = ["nonexistent"]
        self.team.save()
        self.team.refresh_from_db()
        query = EventsQuery(
            kind="EventsQuery",
            select=["event", "person_display_name -- Person"],
            orderBy=["timestamp ASC"],
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        display_names = [row[1]["display_name"] for row in response.results]
        assert set(display_names) == {"id_email", "id_anon"}

    @parameterized.expand(
        [
            (
                "empty_first_prop_falls_through",
                ["name", "email"],
                {"name": "", "email": "user@email.com"},
                "user@email.com",
            ),
            ("all_props_empty_falls_back_to_distinct_id", ["name", "email"], {"name": "", "email": ""}, "id_email"),
            (
                "non_empty_value_still_wins",
                ["name", "email"],
                {"name": "Test User", "email": "user@email.com"},
                "Test User",
            ),
        ]
    )
    def test_person_display_name_field_empty_string_fallthrough(
        self, _name, display_name_properties, person_properties, expected_display_name
    ):
        # An empty-string property should fall through to the next configured property,
        # the same way a missing property does.
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id_email"],
            properties=person_properties,
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_email",
            properties={},
        )
        flush_persons_and_events()

        self.team.person_display_name_properties = display_name_properties
        self.team.save()
        self.team.refresh_from_db()
        query = EventsQuery(
            kind="EventsQuery",
            select=["event", "person_display_name -- Person"],
            orderBy=["timestamp ASC"],
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        display_names = [row[1]["display_name"] for row in response.results]
        assert set(display_names) == {expected_display_name}

    def test_person_display_name_field_with_spaces_in_property_name(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id_spaced"],
            properties={"email": "user@email.com", "Property With Spaces": "Test User With Spaces"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_spaced",
            properties={},
        )
        flush_persons_and_events()

        # Configure the team to use the property with spaces as display name
        self.team.person_display_name_properties = ["Property With Spaces"]
        self.team.save()
        self.team.refresh_from_db()

        query = EventsQuery(
            kind="EventsQuery",
            select=["event", "person_display_name -- Person"],
            orderBy=["timestamp ASC"],
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        display_names = [row[1]["display_name"] for row in response.results]
        assert set(display_names) == {"Test User With Spaces"}

    def test_virtual_property(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id_spaced"],
            properties={
                "email": "user@email.com",
                "Property With Spaces": "Test User With Spaces",
                "$initial_utm_source": "facebook",
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_spaced",
            properties={"utm_source": "facebook"},
        )
        flush_persons_and_events()

        # Configure the team to use the property with spaces as display name
        self.team.person_display_name_properties = ["Property With Spaces"]
        self.team.save()
        self.team.refresh_from_db()

        query = EventsQuery(
            kind="EventsQuery",
            select=["event", "person_display_name -- Person", "person.properties.$virt_initial_channel_type"],
            orderBy=["timestamp ASC"],
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        assert response.results[0][2] == "Organic Social"

    def test_orderby_person_display_name_field(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id_email", "id_anon"],
            properties={"email": "user@email.com", "name": "Test User"},
        )
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["id_email_2", "id_anon_2"],
            properties={"email": "user2@email.com", "name": "Test User 2"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_email",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_email_2",
            properties={},
        )

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_email_2",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="id_anon",
            properties={},
        )
        flush_persons_and_events()

        query = EventsQuery(
            kind="EventsQuery",
            select=["event", "person_display_name -- Person"],
            orderBy=["person_display_name -- Person  DESC"],
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        response = runner.run()
        assert isinstance(response, CachedEventsQueryResponse)
        # Should use default display name property (email)
        display_names = [row[1]["display_name"] for row in response.results]
        assert display_names[0] == "user@email.com"

    def test_presorted_pagination_does_not_double_offset(self):
        self._create_events(
            data=[
                ("p1", "2020-01-11T12:00:01Z", {"idx": 1}),
                ("p1", "2020-01-11T12:00:02Z", {"idx": 2}),
                ("p1", "2020-01-11T12:00:03Z", {"idx": 3}),
                ("p1", "2020-01-11T12:00:04Z", {"idx": 4}),
                ("p1", "2020-01-11T12:00:05Z", {"idx": 5}),
            ]
        )

        all_results = []
        for offset in (0, 2, 4):
            with time_machine.travel("2020-01-12", tick=False):
                query = EventsQuery(
                    kind="EventsQuery",
                    select=["properties.idx", "timestamp"],
                    after="2020-01-10",
                    before="2020-01-13",
                    orderBy=["timestamp ASC"],
                    limit=2,
                    offset=offset,
                )
                runner = EventsQueryRunner(query=query, team=self.team)
                response = runner.run()

            assert isinstance(response, CachedEventsQueryResponse)
            all_results.extend(response.results)

        actual_indices = [row[0] for row in all_results]
        self.assertEqual(actual_indices, ["1", "2", "3", "4", "5"])

    def test_cursor_pagination_sets_before(self):
        query = EventsQuery(
            kind="EventsQuery",
            select=["*"],
            orderBy=["timestamp DESC"],
            limit=10,
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        runner.apply_pagination_cursor("2020-01-11T12:00:00+00:00")

        self.assertEqual(runner.query.before, "2020-01-11T12:00:00+00:00")

    def test_cursor_pagination_sets_after(self):
        query = EventsQuery(
            kind="EventsQuery",
            select=["*"],
            orderBy=["timestamp ASC"],
            limit=10,
        )
        runner = EventsQueryRunner(query=query, team=self.team)
        runner.apply_pagination_cursor("2020-01-11T12:00:00+00:00")

        self.assertEqual(runner.query.after, "2020-01-11T12:00:00+00:00")

    @also_test_with_different_timezones
    @snapshot_clickhouse_queries
    def test_cursor_pagination_multi_page_desc(self):
        self._create_events(
            data=[
                ("p1", "2020-01-11T12:00:05Z", {"idx": "5"}, "00000000-0000-0000-0000-000000000005"),
                ("p1", "2020-01-11T12:00:04Z", {"idx": "4"}, "00000000-0000-0000-0000-000000000004"),
                ("p1", "2020-01-11T12:00:03Z", {"idx": "3"}, "00000000-0000-0000-0000-000000000003"),
                ("p1", "2020-01-11T12:00:02Z", {"idx": "2"}, "00000000-0000-0000-0000-000000000002"),
                ("p1", "2020-01-11T12:00:01Z", {"idx": "1"}, "00000000-0000-0000-0000-000000000001"),
            ]
        )

        all_results = []
        cursor = None
        for _ in range(3):
            with time_machine.travel("2020-01-12", tick=False):
                query = EventsQuery(
                    kind="EventsQuery",
                    select=["properties.idx", "timestamp"],
                    after="2020-01-10",
                    orderBy=["timestamp DESC"],
                    limit=2,
                )
                runner = EventsQueryRunner(query=query, team=self.team)
                if cursor:
                    runner.apply_pagination_cursor(cursor)
                response = runner.run()

            assert isinstance(response, CachedEventsQueryResponse)
            all_results.extend(response.results)

            if response.nextCursor:
                cursor = response.nextCursor
            else:
                break

        actual_indices = [row[0] for row in all_results]
        self.assertEqual(actual_indices, ["5", "4", "3", "2", "1"])

    @also_test_with_different_timezones
    @snapshot_clickhouse_queries
    def test_cursor_pagination_multi_page_asc(self):
        self._create_events(
            data=[
                ("p1", "2020-01-11T12:00:01Z", {"idx": "1"}, "00000000-0000-0000-0000-000000000001"),
                ("p1", "2020-01-11T12:00:02Z", {"idx": "2"}, "00000000-0000-0000-0000-000000000002"),
                ("p1", "2020-01-11T12:00:03Z", {"idx": "3"}, "00000000-0000-0000-0000-000000000003"),
                ("p1", "2020-01-11T12:00:04Z", {"idx": "4"}, "00000000-0000-0000-0000-000000000004"),
                ("p1", "2020-01-11T12:00:05Z", {"idx": "5"}, "00000000-0000-0000-0000-000000000005"),
            ]
        )

        all_results = []
        cursor = None
        for _ in range(3):
            with time_machine.travel("2020-01-12", tick=False):
                query = EventsQuery(
                    kind="EventsQuery",
                    select=["properties.idx", "timestamp"],
                    after="2020-01-10",
                    orderBy=["timestamp ASC"],
                    limit=2,
                )
                runner = EventsQueryRunner(query=query, team=self.team)
                if cursor:
                    runner.apply_pagination_cursor(cursor)
                response = runner.run()

            assert isinstance(response, CachedEventsQueryResponse)
            all_results.extend(response.results)

            if response.nextCursor:
                cursor = response.nextCursor
            else:
                break

        actual_indices = [row[0] for row in all_results]
        self.assertEqual(actual_indices, ["1", "2", "3", "4", "5"])

    @also_test_with_different_timezones
    @snapshot_clickhouse_queries
    def test_cursor_not_returned_for_non_timestamp_order(self):
        self._create_events(
            data=[
                ("p1", "2020-01-11T12:00:01Z", {"idx": "1"}),
                ("p1", "2020-01-11T12:00:02Z", {"idx": "2"}),
                ("p1", "2020-01-11T12:00:03Z", {"idx": "3"}),
            ]
        )

        with time_machine.travel("2020-01-12", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["event", "timestamp"],
                after="2020-01-10",
                orderBy=["event ASC"],
                limit=2,
            )
            runner = EventsQueryRunner(query=query, team=self.team)
            response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)
        self.assertIsNone(response.nextCursor)

    @also_test_with_different_timezones
    @snapshot_clickhouse_queries
    def test_cursor_not_returned_for_aggregation_query(self):
        self._create_events(
            data=[
                ("p1", "2020-01-11T12:00:01Z", {}),
                ("p2", "2020-01-11T12:00:02Z", {}),
            ]
        )

        with time_machine.travel("2020-01-12", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["count()", "timestamp"],
                after="2020-01-10",
                limit=2,
            )
            runner = EventsQueryRunner(query=query, team=self.team)
            response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)
        self.assertIsNone(response.nextCursor)

    @also_test_with_different_timezones
    @snapshot_clickhouse_queries
    def test_cursor_with_star_select(self):
        self._create_events(
            data=[
                ("p1", "2020-01-11T12:00:03Z", {}),
                ("p1", "2020-01-11T12:00:02Z", {}),
                ("p1", "2020-01-11T12:00:01Z", {}),
            ]
        )

        with time_machine.travel("2020-01-12", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["*"],
                after="2020-01-10",
                orderBy=["timestamp DESC"],
                limit=2,
            )
            runner = EventsQueryRunner(query=query, team=self.team)
            response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert response.nextCursor is not None
        cursor_timestamp = response.nextCursor.split("|")[0]
        self.assertEqual(datetime.fromisoformat(cursor_timestamp), datetime.fromisoformat("2020-01-11T12:00:02Z"))

    def test_cursor_pagination_advances_through_identical_timestamps(self):
        # Bulk imports (e.g. Amplitude) land many events on the same second. An exclusive
        # `timestamp <` cursor drops every tied event past the page limit; the uuid tiebreaker
        # must page through all of them exactly once.
        shared_timestamp = "2020-01-11T12:00:00Z"
        self._create_events(
            data=[
                ("p1", shared_timestamp, {"idx": str(i)}, f"00000000-0000-0000-0000-00000000000{i}")
                for i in range(1, 6)
            ]
        )

        all_indices: list[str] = []
        cursor = None
        for _ in range(5):
            with time_machine.travel("2020-01-12", tick=False):
                query = EventsQuery(
                    kind="EventsQuery",
                    select=["uuid", "properties.idx", "timestamp"],
                    after="2020-01-10",
                    orderBy=["timestamp DESC"],
                    limit=2,
                )
                runner = EventsQueryRunner(query=query, team=self.team)
                if cursor:
                    runner.apply_pagination_cursor(cursor)
                response = runner.run()

            assert isinstance(response, CachedEventsQueryResponse)
            all_indices.extend(row[1] for row in response.results)

            if response.nextCursor:
                cursor = response.nextCursor
            else:
                break

        self.assertEqual(sorted(all_indices), ["1", "2", "3", "4", "5"])

    def test_action_steps_filters_events(self):
        self._create_events(
            data=[
                ("p1", "2020-01-11T12:00:01Z", {"$current_url": "https://example.com/page"}),
            ],
            event="$pageview",
        )
        self._create_events(
            data=[
                ("p2", "2020-01-11T12:00:02Z", {}),
            ],
            event="custom_event",
        )

        with time_machine.travel("2020-01-12", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["*"],
                after="2020-01-10",
                actionSteps=[EventsQueryActionStep(event="$pageview")],
            )
            runner = EventsQueryRunner(query=query, team=self.team)
            response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0][0]["event"], "$pageview")

    def _set_flag_evaluations_mode(self, mode: FlagEvaluationsMode) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization, defaults={"flag_evaluations_mode": mode}
        )

    def _insert_flag_evaluation(
        self,
        distinct_id: str,
        person_id: uuid.UUID,
        timestamp: datetime = FLAG_CALL_TIMESTAMP,
        properties: dict[str, Any] | None = None,
    ) -> uuid.UUID:
        row_uuid = uuid.uuid4()
        sync_execute(
            """
            INSERT INTO writable_flag_evaluations
                (uuid, event, properties, timestamp, team_id, distinct_id, created_at, person_id)
            VALUES
            """,
            [
                (
                    str(row_uuid),
                    "$feature_flag_called",
                    json.dumps(properties or {"$feature_flag": FLAG_EVALUATIONS_FLAG_KEY}),
                    timestamp,
                    self.team.pk,
                    distinct_id,
                    timestamp,
                    str(person_id),
                )
            ],
        )
        return row_uuid

    def _create_flag_calls_in_both_tables(self, person_id: uuid.UUID | None = None) -> uuid.UUID:
        self._create_events(
            data=[("events-user", FLAG_CALL_TIMESTAMP.isoformat(), {"$feature_flag": EVENTS_FLAG_KEY})],
            event="$feature_flag_called",
        )
        flush_persons_and_events()

        return self._insert_flag_evaluation(
            FLAG_EVALUATIONS_DISTINCT_ID,
            person_id or uuid.uuid4(),
            properties={
                "$feature_flag": FLAG_EVALUATIONS_FLAG_KEY,
                "$feature_flag_response": "variant-a",
                "$current_url": "https://example.com/pricing",
                "$lib": "web",
                "$group_0": FLAG_EVALUATIONS_GROUP_KEY,
            },
        )

    @parameterized.expand(
        [
            (
                "person_property_filter",
                [PersonPropertyFilter(key="email", value=FLAG_EVALUATIONS_EMAIL, operator=PropertyOperator.EXACT)],
                False,
                None,
            ),
            ("test_account_filter", [], True, None),
            (
                "person_id_pushdown_turned_off",
                [PersonPropertyFilter(key="email", value=FLAG_EVALUATIONS_EMAIL, operator=PropertyOperator.EXACT)],
                False,
                False,
            ),
        ]
    )
    def test_flag_evaluations_only_organization_reads_flag_calls_from_flag_evaluations(
        self,
        _name: str,
        person_filters: list[PersonPropertyFilter],
        filter_test_accounts: bool,
        person_id_pushdown: bool | None,
    ):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        self.team.test_account_filters = [
            {"key": "email", "type": "person", "value": "test-account", "operator": "not_icontains"}
        ]
        self.team.save()
        person = _create_person(
            team_id=self.team.pk,
            distinct_ids=[FLAG_EVALUATIONS_DISTINCT_ID],
            properties={"email": FLAG_EVALUATIONS_EMAIL},
        )
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
            created_at=FLAG_CALL_TIMESTAMP - timedelta(days=1),
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key=FLAG_EVALUATIONS_GROUP_KEY,
            properties={"industry": "software"},
        )
        test_account = _create_person(
            team_id=self.team.pk,
            distinct_ids=["flag-test-account"],
            properties={"email": "tester@test-account.example.com"},
        )
        row_uuid = self._create_flag_calls_in_both_tables(person_id=person.uuid)
        self._insert_flag_evaluation(
            "flag-test-account",
            test_account.uuid,
            properties={"$feature_flag": FLAG_EVALUATIONS_FLAG_KEY, "$group_0": FLAG_EVALUATIONS_GROUP_KEY},
        )

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=[
                    "*",
                    "event",
                    "person_display_name -- Person",
                    "coalesce(properties.$current_url, properties.$screen_name) -- Url / Screen",
                    "properties.$lib",
                    "timestamp",
                    "properties.$feature_flag_response",
                    "elements_chain",
                    "person_mode",
                ],
                event="$feature_flag_called",
                properties=[
                    EventPropertyFilter(
                        key="$feature_flag", value=FLAG_EVALUATIONS_FLAG_KEY, operator=PropertyOperator.EXACT
                    ),
                    *person_filters,
                    GroupPropertyFilter(
                        key="industry", value="software", operator=PropertyOperator.EXACT, group_type_index=0
                    ),
                ],
                filterTestAccounts=filter_test_accounts,
                after="-30d",
                modifiers=HogQLQueryModifiers(personIdPushdown=person_id_pushdown),
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team).run()

        page_queries = [query for query in queries if re.search(r"\bFROM\s+flag_evaluations\b", query)]
        assert len(page_queries) == 1
        assert len(FLAG_EVALUATIONS_PERSONS_JOIN.findall(page_queries[0])) == 1
        assert isinstance(response, CachedEventsQueryResponse)
        assert f"in(flag_key, tuple('{FLAG_EVALUATIONS_FLAG_KEY}'))" in response.hogql
        expect_pushdown = person_id_pushdown is not False
        assert ("globalIn(person.id, (SELECT DISTINCT" in " ".join(page_queries[0].split())) is expect_pushdown
        assert "properties.$feature_flag," not in response.hogql
        assert len(response.results) == 1
        star, *columns = response.results[0]
        assert {
            "uuid": str(star["uuid"]),
            "event": star["event"],
            "distinct_id": star["distinct_id"],
            "flag_key": star["properties"]["$feature_flag"],
            "elements_chain": star["elements_chain"],
        } == {
            "uuid": str(row_uuid),
            "event": "$feature_flag_called",
            "distinct_id": FLAG_EVALUATIONS_DISTINCT_ID,
            "flag_key": FLAG_EVALUATIONS_FLAG_KEY,
            "elements_chain": "",
        }
        assert columns == [
            "$feature_flag_called",
            {
                "display_name": FLAG_EVALUATIONS_EMAIL,
                "id": str(person.uuid),
                "distinct_id": FLAG_EVALUATIONS_DISTINCT_ID,
            },
            "https://example.com/pricing",
            "web",
            FLAG_CALL_TIMESTAMP,
            "variant-a",
            "",
            "full",
        ]

    def test_flag_evaluations_only_organization_lists_one_persons_flag_calls_by_person_id(self):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        person = _create_person(
            team_id=self.team.pk,
            distinct_ids=[FLAG_EVALUATIONS_DISTINCT_ID, "flag-user-second-device"],
            properties={"email": FLAG_EVALUATIONS_EMAIL},
        )
        other_person = _create_person(team_id=self.team.pk, distinct_ids=["other-flag-user"])
        first_device_call = self._create_flag_calls_in_both_tables(person_id=person.uuid)
        second_device_call = self._insert_flag_evaluation(
            "flag-user-second-device",
            person.uuid,
            timestamp=FLAG_CALL_TIMESTAMP - timedelta(minutes=5),
            properties={"$feature_flag": "second-device-flag", "$feature_flag_response": True, "$lib": "posthog-ios"},
        )
        self._insert_flag_evaluation("other-flag-user", other_person.uuid)

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=[
                    "*",
                    "properties.$feature_flag",
                    "properties.$feature_flag_response",
                    "coalesce(properties.$current_url, properties.$screen_name) -- Url / Screen",
                    "properties.$lib",
                    "timestamp",
                ],
                event="$feature_flag_called",
                personId=str(person.uuid),
                after="-24h",
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team).run()

        assert len([query for query in queries if re.search(r"\bFROM\s+flag_evaluations\b", query)]) == 1
        assert isinstance(response, CachedEventsQueryResponse)
        assert [(str(star["uuid"]), *columns) for star, *columns in response.results] == [
            (
                str(first_device_call),
                FLAG_EVALUATIONS_FLAG_KEY,
                "variant-a",
                "https://example.com/pricing",
                "web",
                FLAG_CALL_TIMESTAMP,
            ),
            (
                str(second_device_call),
                "second-device-flag",
                "true",
                None,
                "posthog-ios",
                FLAG_CALL_TIMESTAMP - timedelta(minutes=5),
            ),
        ]

    def test_flag_evaluations_only_organization_lists_one_groups_flag_calls_by_group_key(self):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
            created_at=FLAG_CALL_TIMESTAMP + timedelta(days=1),
        )
        person = _create_person(
            team_id=self.team.pk,
            distinct_ids=[FLAG_EVALUATIONS_DISTINCT_ID],
            properties={"email": FLAG_EVALUATIONS_EMAIL},
        )
        group_call = self._create_flag_calls_in_both_tables(person_id=person.uuid)
        self._create_events(
            data=[
                (
                    "events-group-user",
                    FLAG_CALL_TIMESTAMP.isoformat(),
                    {"$feature_flag": EVENTS_FLAG_KEY, "$group_0": FLAG_EVALUATIONS_GROUP_KEY},
                )
            ],
            event="$feature_flag_called",
        )
        flush_persons_and_events()
        self._insert_flag_evaluation(
            "other-group-user",
            uuid.uuid4(),
            properties={"$feature_flag": FLAG_EVALUATIONS_FLAG_KEY, "$group_0": "other-org"},
        )

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=[
                    "*",
                    "properties.$feature_flag",
                    "properties.$feature_flag_response",
                    "person_display_name -- Person",
                    "coalesce(properties.$current_url, properties.$screen_name) -- Url / Screen",
                    "properties.$lib",
                    "timestamp",
                ],
                event="$feature_flag_called",
                fixedProperties=[
                    EventPropertyFilter(
                        key="$group_0", value=FLAG_EVALUATIONS_GROUP_KEY, operator=PropertyOperator.EXACT
                    )
                ],
                after="-24h",
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team).run()

        page_queries = [query for query in queries if re.search(r"\bFROM\s+flag_evaluations\b", query)]
        assert len(page_queries) == 1
        assert "in(flag_evaluations.`$group_0`, tuple('flag-org'))" in page_queries[0], page_queries[0]
        assert isinstance(response, CachedEventsQueryResponse)
        assert [(str(star["uuid"]), *columns) for star, *columns in response.results] == [
            (
                str(group_call),
                FLAG_EVALUATIONS_FLAG_KEY,
                "variant-a",
                {
                    "display_name": FLAG_EVALUATIONS_EMAIL,
                    "id": str(person.uuid),
                    "distinct_id": FLAG_EVALUATIONS_DISTINCT_ID,
                },
                "https://example.com/pricing",
                "web",
                FLAG_CALL_TIMESTAMP,
            ),
        ]

    @parameterized.expand(
        [
            ("missing_flag_key", "$feature_flag", "", {"$lib": "web"}),
            ("missing_group_key", "$group_0", "", {"$lib": "web"}),
            ("null_group_key", "$group_0", "null", {"$feature_flag": FLAG_EVALUATIONS_FLAG_KEY, "$group_0": None}),
        ]
    )
    def test_flag_evaluations_only_organization_null_sentinel_filter_matches_no_flag_call(
        self, _name: str, key: str, value: str, properties: dict[str, Any]
    ):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        self._insert_flag_evaluation(FLAG_EVALUATIONS_DISTINCT_ID, uuid.uuid4(), properties=properties)

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["*"],
                event="$feature_flag_called",
                properties=[EventPropertyFilter(key=key, value=value, operator=PropertyOperator.EXACT)],
                after="-24h",
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team).run()

        page_queries = [query for query in queries if re.search(r"\bFROM\s+flag_evaluations\b", query)]
        assert len(page_queries) == 1
        assert "in(flag_evaluations.flag_key" not in page_queries[0]
        assert "in(flag_evaluations.`$group_0`" not in page_queries[0]
        assert isinstance(response, CachedEventsQueryResponse)
        assert response.results == []

    @parameterized.expand(
        [
            (
                "flag_evaluations_only_with_the_events_list_filter",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                {"events": ["$feature_flag_called"]},
                FLAG_EVALUATIONS_FLAG_KEY,
            ),
            (
                "events_mode",
                FlagEvaluationsMode.EVENTS,
                {"event": "$feature_flag_called"},
                EVENTS_FLAG_KEY,
            ),
            (
                "read_flag_evaluations_mode",
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                {"event": "$feature_flag_called"},
                FLAG_EVALUATIONS_FLAG_KEY,
            ),
            (
                "read_flag_evaluations_mode_while_reads_are_forced_to_events",
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                {"event": "$feature_flag_called"},
                EVENTS_FLAG_KEY,
                True,
            ),
            (
                "flag_evaluations_only_without_an_event_filter",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                {},
                EVENTS_FLAG_KEY,
            ),
            # A filter that mixes flag calls with other events reads the union, which takes new flag calls from
            # flag_evaluations.
            (
                "flag_evaluations_only_with_a_second_event_in_the_filter",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                {"event": "$feature_flag_called", "events": ["$pageview"]},
                FLAG_EVALUATIONS_FLAG_KEY,
            ),
            (
                "flag_evaluations_only_with_action_steps",
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                {"event": "$feature_flag_called", "actionSteps": [EventsQueryActionStep(event="$feature_flag_called")]},
                FLAG_EVALUATIONS_FLAG_KEY,
            ),
        ]
    )
    def test_flag_calls_are_read_from_flag_evaluations_only_for_an_exact_flag_called_filter(
        self,
        _name: str,
        mode: FlagEvaluationsMode,
        query_filter: dict[str, Any],
        expected_flag_key: str,
        reads_forced_to_events: bool = False,
    ):
        # The native JSON events table holds no flag calls.
        # FLAG_EVALUATIONS_READS_FORCE_EVENTS therefore does not move its reads to events.
        if reads_forced_to_events and settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            expected_flag_key = FLAG_EVALUATIONS_FLAG_KEY
        self._set_flag_evaluations_mode(mode)
        self._create_flag_calls_in_both_tables()

        with (
            time_machine.travel("2020-01-11T12:01:00Z", tick=False),
            override_instance_config("FLAG_EVALUATIONS_READS_FORCE_EVENTS", reads_forced_to_events),
        ):
            query = EventsQuery(kind="EventsQuery", select=["properties.$feature_flag"], after="-30d", **query_filter)
            response = EventsQueryRunner(query=query, team=self.team).run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert [row[0] for row in response.results] == [expected_flag_key]

    def test_first_ingestion_refreshes_a_cached_empty_events_list(self) -> None:
        query = EventsQuery(kind="EventsQuery", select=["event"], after="-1h", orderBy=["timestamp DESC"])

        def read_events() -> CachedEventsQueryResponse:
            response = EventsQueryRunner(query=query, team=self.team).run()
            assert isinstance(response, CachedEventsQueryResponse)
            return response

        self.team.ingested_event = False
        with time_machine.travel("2026-01-15T12:00:00Z", tick=False) as clock:
            assert read_events().results == []
            assert read_events().is_cached

            clock.shift(timedelta(seconds=10))
            _create_event(team=self.team, distinct_id="visitor", event="order_placed")
            flush_persons_and_events()
            self.team.ingested_event = True
            clock.shift(timedelta(seconds=1))

            after = read_events()
            assert [row[0] for row in after.results] == ["order_placed"]

            repeated = read_events()
            assert repeated.is_cached
            assert repeated.results == after.results

    def test_forcing_reads_to_events_skips_a_list_cached_from_flag_evaluations(self):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.READ_FLAG_EVALUATIONS)
        self._create_flag_calls_in_both_tables()
        query = EventsQuery(
            kind="EventsQuery", select=["properties.$feature_flag"], event="$feature_flag_called", after="-30d"
        )

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            from_flag_evaluations = EventsQueryRunner(query=query, team=self.team).run()
            with override_instance_config("FLAG_EVALUATIONS_READS_FORCE_EVENTS", True):
                from_events = EventsQueryRunner(query=query, team=self.team).run()

        assert isinstance(from_flag_evaluations, CachedEventsQueryResponse)
        assert isinstance(from_events, CachedEventsQueryResponse)
        assert [row[0] for row in from_flag_evaluations.results] == [FLAG_EVALUATIONS_FLAG_KEY]
        forced_flag_key = (
            FLAG_EVALUATIONS_FLAG_KEY if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA else EVENTS_FLAG_KEY
        )
        assert [row[0] for row in from_events.results] == [forced_flag_key]

    @parameterized.expand(
        [
            ("a_flag_key_matcher", [FLAG_KEY_MATCHER], [("2020-01-10", 2), ("2020-01-11", 1)], True),
            # The flag_key filter stays inside its OR branch, so the all-events branch still counts the other flag.
            (
                "a_flag_key_matcher_or_all_events",
                [
                    FLAG_KEY_MATCHER,
                    PropertyGroupFilterValue(type=FilterLogicalOperator.AND_, values=[HogQLPropertyFilter(key="true")]),
                ],
                [("2020-01-10", 2), ("2020-01-11", 2)],
                True,
            ),
            # A destination with no event or action matcher sends an empty OR, which matches every flag call.
            ("no_matcher", [], [("2020-01-10", 2), ("2020-01-11", 2)], False),
            (
                "a_person_filter_with_a_query_mode_that_reads_stored_properties",
                [PERSON_EMAIL_MATCHER],
                [("2020-01-11", 1)],
                False,
                PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
            ),
            (
                "a_person_filter_with_the_other_query_mode_that_reads_stored_properties",
                [PERSON_EMAIL_MATCHER],
                [("2020-01-11", 1)],
                False,
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
            ),
            (
                "a_person_filter_with_no_query_mode_on_a_team_that_defaults_to_stored_properties",
                [PERSON_EMAIL_MATCHER],
                [("2020-01-10", 1)],
                False,
                None,
                True,
            ),
        ]
    )
    def test_flag_evaluations_only_organization_counts_matched_flag_calls_per_day(
        self,
        _name: str,
        matchers: list[PropertyGroupFilterValue],
        expected: list[tuple[str, int]],
        reads_flag_key: bool,
        query_mode: PersonsOnEventsMode | None = None,
        joins_persons: bool = False,
    ):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        self.team.modifiers = {"personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS}
        self.team.save()
        self._create_events(
            data=[("events-user", FLAG_CALL_TIMESTAMP.isoformat(), {"$feature_flag": FLAG_EVALUATIONS_FLAG_KEY})],
            event="$feature_flag_called",
        )
        stored_match = _create_person(
            team_id=self.team.pk, distinct_ids=["stored-match-user"], properties={"email": "renamed@example.com"}
        )
        current_match = _create_person(
            team_id=self.team.pk, distinct_ids=["current-match-user"], properties={"email": FLAG_EVALUATIONS_EMAIL}
        )
        flush_persons_and_events()
        for timestamp in [FLAG_CALL_TIMESTAMP - timedelta(days=1), FLAG_CALL_TIMESTAMP]:
            _create_flag_evaluations(
                self.team.pk, FLAG_EVALUATIONS_FLAG_KEY, timestamp=timestamp, distinct_id=FLAG_EVALUATIONS_DISTINCT_ID
            )
        _create_flag_evaluations(
            self.team.pk,
            "another-flag",
            timestamp=FLAG_CALL_TIMESTAMP,
            distinct_id="stored-match-user",
            person_id=stored_match.uuid,
            person_properties={"email": FLAG_EVALUATIONS_EMAIL},
        )
        _create_flag_evaluations(
            self.team.pk,
            FLAG_EVALUATIONS_FLAG_KEY,
            timestamp=FLAG_CALL_TIMESTAMP - timedelta(days=1),
            distinct_id="current-match-user",
            person_id=current_match.uuid,
            person_properties={"email": "before-rename@example.com"},
        )
        # The shape a destination's volume estimate sends: one OR branch per matcher, ANDed with the global filters.
        matcher = PropertyGroupFilter(
            type=FilterLogicalOperator.AND_,
            values=[PropertyGroupFilterValue(type=FilterLogicalOperator.OR_, values=matchers)],
        )

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                event="$feature_flag_called",
                select=["toDate(timestamp)", "count()"],
                fixedProperties=[matcher],
                after="-8d",
                orderBy=["toDate(timestamp) ASC"],
                modifiers=HogQLQueryModifiers(personsOnEventsMode=query_mode),
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team).run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert [(str(day), count) for day, count in response.results] == expected
        assert (f"in(flag_key, tuple('{FLAG_EVALUATIONS_FLAG_KEY}'))" in (response.hogql or "")) is reads_flag_key
        page_queries = [sql for sql in queries if re.search(r"\bFROM\s+flag_evaluations\b", sql)]
        assert len(page_queries) == 1
        assert bool(FLAG_EVALUATIONS_PERSONS_JOIN.search(page_queries[0])) is joins_persons

    @parameterized.expand([("range_older_than_retention", "-180d"), ("all_time", "all")])
    def test_flag_evaluations_list_stops_at_the_retention_window(self, _name: str, after: str):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.READ_FLAG_EVALUATIONS)
        self._insert_flag_evaluation("recent-user", uuid.uuid4())
        self._insert_flag_evaluation(
            "first-retained-day-user",
            uuid.uuid4(),
            timestamp=start_of_day(FLAG_CALL_TIMESTAMP - timedelta(days=FLAG_EVALUATIONS_RETENTION_DAYS)),
        )
        self._insert_flag_evaluation(
            "past-retention-user",
            uuid.uuid4(),
            timestamp=start_of_day(FLAG_CALL_TIMESTAMP - timedelta(days=FLAG_EVALUATIONS_RETENTION_DAYS))
            - timedelta(seconds=1),
        )

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(kind="EventsQuery", select=["distinct_id"], event="$feature_flag_called", after=after)
            response = EventsQueryRunner(query=query, team=self.team).run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert sorted(row[0] for row in response.results) == ["first-retained-day-user", "recent-user"]

    def test_flag_evaluations_person_filter_matches_each_of_the_persons_distinct_ids(self):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        _create_person(team_id=self.team.pk, distinct_ids=["id1", "id2"])
        flush_persons_and_events()
        person = get_person_by_distinct_id(self.team.pk, "id1")
        assert person is not None
        self._insert_flag_evaluation("id1", person.uuid)
        self._insert_flag_evaluation("id2", person.uuid)
        self._insert_flag_evaluation("someone-else", uuid.uuid4())

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["distinct_id"],
                event="$feature_flag_called",
                personId=str(person.pk),
                after="-30d",
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team).run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert sorted(row[0] for row in response.results) == ["id1", "id2"]
        page_queries = [sql for sql in queries if re.search(r"\bFROM\s+flag_evaluations\b", sql)]
        assert len(page_queries) == 1
        assert (
            "in(cityHash64(flag_evaluations.distinct_id), tuple(cityHash64('id1'), cityHash64('id2')))"
            in page_queries[0]
        )
        assert "in(flag_evaluations.distinct_id, tuple('id1', 'id2'))" in page_queries[0]

    @snapshot_clickhouse_queries
    def test_flag_evaluations_person_display_names_resolve_each_rows_person_id(self):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        first = _create_person(
            team_id=self.team.pk, distinct_ids=["first-user"], properties={"email": "first-user@example.com"}
        )
        merged = _create_person(
            team_id=self.team.pk,
            distinct_ids=["merged-user", "merged-user-anon"],
            properties={"email": "merged-user@example.com"},
        )
        unnamed = _create_person(team_id=self.team.pk, distinct_ids=["unnamed-user"], properties={"plan": "free"})
        flush_persons_and_events()
        orphan_person_id = uuid.UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b")
        self._insert_flag_evaluation("first-user", first.uuid)
        # The stored person_id has no person row. Only the override resolves this distinct_id to the merged person.
        self._insert_flag_evaluation("merged-user-anon", uuid.uuid4(), FLAG_CALL_TIMESTAMP + timedelta(seconds=1))
        self._insert_flag_evaluation("orphan-user", orphan_person_id, FLAG_CALL_TIMESTAMP + timedelta(seconds=2))
        self._insert_flag_evaluation("first-user", first.uuid, FLAG_CALL_TIMESTAMP + timedelta(seconds=3))
        self._insert_flag_evaluation("unnamed-user", unnamed.uuid, FLAG_CALL_TIMESTAMP + timedelta(seconds=4))
        sync_execute(
            "INSERT INTO person_distinct_id_overrides (team_id, distinct_id, person_id, version, is_deleted) VALUES",
            [(self.team.pk, "merged-user-anon", str(merged.uuid), 1, 0)],
        )

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["person_display_name -- Person"],
                event="$feature_flag_called",
                orderBy=["timestamp ASC"],
                after="-30d",
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team).run()

        page_queries = [query for query in queries if re.search(r"\bFROM\s+flag_evaluations\b", query)]
        assert len(page_queries) == 1
        assert not re.search(r"\bFROM\s+person\b", page_queries[0])
        lookup_queries = [query for query in queries if re.search(r"\bFROM\s+person\b", query)]
        assert len(lookup_queries) == 1
        assert lookup_queries[0].index("toUUIDOrNull") < lookup_queries[0].index("GROUP BY")
        assert isinstance(response, CachedEventsQueryResponse)
        assert [row[0] for row in response.results] == [
            {"display_name": "first-user@example.com", "id": str(first.uuid), "distinct_id": "first-user"},
            {"display_name": "merged-user@example.com", "id": str(merged.uuid), "distinct_id": "merged-user-anon"},
            {"display_name": "orphan-user", "id": str(orphan_person_id), "distinct_id": "orphan-user"},
            {"display_name": "first-user@example.com", "id": str(first.uuid), "distinct_id": "first-user"},
            {"display_name": "unnamed-user", "id": str(unnamed.uuid), "distinct_id": "unnamed-user"},
        ]

    @parameterized.expand(
        [
            ("display_name_lookup", ["timestamp ASC"]),
            ("persons_join", ["person_display_name -- Person ASC"]),
        ]
    )
    def test_flag_evaluations_person_display_name_follows_a_merge_on_a_team_that_reads_the_stored_person(
        self, _name: str, order_by: list[str]
    ):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        self.team.modifiers = {"personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS}
        self.team.save()
        merged = _create_person(
            team_id=self.team.pk,
            distinct_ids=["merged-user", "merged-user-anon"],
            properties={"email": "merged-user@example.com"},
        )
        flush_persons_and_events()
        self._insert_flag_evaluation("merged-user-anon", uuid.uuid4())
        sync_execute(
            "INSERT INTO person_distinct_id_overrides (team_id, distinct_id, person_id, version, is_deleted) VALUES",
            [(self.team.pk, "merged-user-anon", str(merged.uuid), 1, 0)],
        )

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["person_display_name -- Person"],
                event="$feature_flag_called",
                orderBy=order_by,
                after="-30d",
            )
            response = EventsQueryRunner(query=query, team=self.team).run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert [row[0] for row in response.results] == [
            {"display_name": "merged-user@example.com", "id": str(merged.uuid), "distinct_id": "merged-user-anon"}
        ]

    def test_flag_evaluations_person_join_stays_out_of_a_batchs_shared_database(self):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        self.team.modifiers = {"personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS}
        self.team.save()
        query = EventsQuery(
            kind="EventsQuery", select=["person_display_name -- Person"], event="$feature_flag_called", after="-30d"
        )
        runner = EventsQueryRunner(query=query, team=self.team)

        with sharing_databases(SharedDatabases()):
            runner.calculate()
            shared = Database.create_for(team=self.team, modifiers=runner.modifiers)

        assert runner.shared_database is not shared

    @parameterized.expand([("default_order", None), ("requested_order", ["person_display_name -- Person ASC"])])
    def test_flag_evaluations_sort_by_person_display_name(self, _name: str, order_by: list[str] | None):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        first_by_name = _create_person(
            team_id=self.team.pk, distinct_ids=["zz-user"], properties={"email": "aa@example.com"}
        )
        last_by_name = _create_person(
            team_id=self.team.pk, distinct_ids=["aa-user"], properties={"email": "zz@example.com"}
        )
        flush_persons_and_events()
        self._insert_flag_evaluation("aa-user", last_by_name.uuid)
        self._insert_flag_evaluation("zz-user", first_by_name.uuid)

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["person_display_name -- Person"],
                event="$feature_flag_called",
                orderBy=order_by,
                after="-30d",
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team).run()

        assert len([query for query in queries if re.search(r"\bFROM\s+person\b", query)]) == 1
        assert isinstance(response, CachedEventsQueryResponse)
        assert [row[0]["display_name"] for row in response.results] == ["aa@example.com", "zz@example.com"]

    def _enable_property_access_control(self) -> None:
        from posthog.constants import AvailableFeature

        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()

    @time_machine.travel("2020-01-11T12:00:05Z", tick=False)
    def test_restricted_person_properties_stripped_from_person_column(self):
        from products.access_control.backend.models.property_access_control import PropertyAccessControl
        from products.access_control.backend.property_access_control import PropertyAccessLevel
        from products.event_definitions.backend.models import PropertyDefinition

        self._enable_property_access_control()

        _create_person(
            team_id=self.team.pk,
            distinct_ids=["p1"],
            properties={"email": "secret@example.com", "name": "Test User"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:01Z",
            properties={"$browser": "Chrome"},
        )
        flush_persons_and_events()

        # restrict "email" person property
        prop_def = PropertyDefinition.objects.create(
            team=self.team,
            name="email",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.NONE.value,
        )

        query = EventsQuery(select=["person"], after="2020-01-10")
        runner = EventsQueryRunner(query=query, team=self.team, user=self.user)
        response = runner.run()

        assert isinstance(response, CachedEventsQueryResponse)
        assert len(response.results) > 0
        person_data = response.results[0][0]
        assert "email" not in person_data["properties"]
        assert "name" in person_data["properties"]

    @parameterized.expand(
        [
            ("event_property", PropertyDefinition.Type.EVENT, "secret_field", "properties.secret_field"),
            ("person_property_in_set", PropertyDefinition.Type.PERSON, "secret_field", "properties.$set.secret_field"),
        ]
    )
    @time_machine.travel("2020-01-11T12:00:05Z", tick=False)
    def test_restricted_property_in_select_raises_error(
        self, _name: str, property_type: int, property_name: str, select: str
    ) -> None:
        from posthog.hogql.errors import ResolutionError

        from products.access_control.backend.models.property_access_control import PropertyAccessControl
        from products.access_control.backend.property_access_control import PropertyAccessLevel

        self._enable_property_access_control()

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:01Z",
            properties={"secret_field": "hidden", "$set": {"secret_field": "hidden"}},
        )
        flush_persons_and_events()

        prop_def = PropertyDefinition.objects.create(
            team=self.team,
            name=property_name,
            type=property_type,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.NONE.value,
        )

        query = EventsQuery(select=[select], after="2020-01-10")
        runner = EventsQueryRunner(query=query, team=self.team, user=self.user)
        with self.assertRaises(ResolutionError):
            runner.run()

    @time_machine.travel("2020-01-11T12:00:05Z", tick=False)
    def test_restricted_display_property_does_not_break_person_display_name(self):
        from products.access_control.backend.models.property_access_control import PropertyAccessControl
        from products.access_control.backend.property_access_control import PropertyAccessLevel
        from products.event_definitions.backend.models import PropertyDefinition

        self._enable_property_access_control()

        _create_person(
            team_id=self.team.pk,
            distinct_ids=["p1"],
            properties={"email": "secret@example.com", "name": "Test User"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:01Z",
            properties={},
        )
        flush_persons_and_events()

        # restrict "email", the first default display-name property
        prop_def = PropertyDefinition.objects.create(
            team=self.team,
            name="email",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.NONE.value,
        )

        query = EventsQuery(select=["person_display_name -- Person"], after="2020-01-10")
        runner = EventsQueryRunner(query=query, team=self.team, user=self.user)
        response = runner.run()

        # The query must succeed and mask the restricted value, not raise.
        assert isinstance(response, CachedEventsQueryResponse)
        assert len(response.results) > 0
        assert response.results[0][0]["display_name"] == "Test User"

    def test_flag_evaluations_person_display_names_mask_restricted_person_properties(self):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        self._enable_property_access_control()
        person = _create_person(
            team_id=self.team.pk,
            distinct_ids=[FLAG_EVALUATIONS_DISTINCT_ID],
            properties={"email": FLAG_EVALUATIONS_EMAIL, "name": "Flag User"},
        )
        flush_persons_and_events()
        self._insert_flag_evaluation(FLAG_EVALUATIONS_DISTINCT_ID, person.uuid)
        prop_def = PropertyDefinition.objects.create(
            team=self.team,
            name="email",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.NONE.value,
        )

        with time_machine.travel("2020-01-11T12:01:00Z", tick=False):
            query = EventsQuery(
                kind="EventsQuery",
                select=["person_display_name -- Person"],
                event="$feature_flag_called",
                orderBy=["timestamp ASC"],
                after="-30d",
            )
            with self.capture_select_queries() as queries:
                response = EventsQueryRunner(query=query, team=self.team, user=self.user).run()

        page_queries = [query for query in queries if re.search(r"\bFROM\s+flag_evaluations\b", query)]
        assert len(page_queries) == 1
        assert not re.search(r"\bFROM\s+person\b", page_queries[0])
        assert isinstance(response, CachedEventsQueryResponse)
        assert [row[0]["display_name"] for row in response.results] == ["Flag User"]

    @time_machine.travel("2020-01-11T12:00:05Z", tick=False)
    def test_users_with_different_restrictions_get_different_cache_keys(self):
        self._enable_property_access_control()

        # create a second user in the same org
        other_user = self._create_user("other@posthog.com")
        OrganizationMembership.objects.get(user=other_user, organization=self.organization)

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:01Z",
            properties={"secret_field": "hidden", "public_field": "visible"},
        )
        flush_persons_and_events()

        prop_def = PropertyDefinition.objects.create(
            team=self.team,
            name="secret_field",
            type=PropertyDefinition.Type.EVENT,
        )
        # default: no access
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # self.user gets read_write override
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.READ_WRITE.value,
            organization_member=self.organization_membership,
        )

        query = EventsQuery(select=["event", "properties.public_field"], after="2020-01-10")

        # the unrestricted user and the restricted user should get different cache keys
        runner_unrestricted = EventsQueryRunner(query=query, team=self.team, user=self.user)
        runner_restricted = EventsQueryRunner(query=query, team=self.team, user=other_user)

        key_unrestricted = runner_unrestricted.get_cache_key()
        key_restricted = runner_restricted.get_cache_key()

        assert key_unrestricted != key_restricted, (
            "Users with different property access restrictions must get different cache keys"
        )

    @time_machine.travel("2020-01-11T12:00:05Z", tick=False)
    def test_users_without_restrictions_share_cache_key(self):
        # no property access control rules — both users should share the same cache key
        other_user = self._create_user("other@posthog.com")

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:01Z",
        )
        flush_persons_and_events()

        query = EventsQuery(select=["event"], after="2020-01-10")

        runner_a = EventsQueryRunner(query=query, team=self.team, user=self.user)
        runner_b = EventsQueryRunner(query=query, team=self.team, user=other_user)

        assert runner_a.get_cache_key() == runner_b.get_cache_key(), (
            "Users without property access restrictions should share the same cache key"
        )

    @time_machine.travel("2020-01-11T12:00:05Z", tick=False)
    def test_cached_results_not_served_across_restriction_boundaries(self):
        from products.access_control.backend.models.property_access_control import PropertyAccessControl
        from products.access_control.backend.property_access_control import PropertyAccessLevel
        from products.event_definitions.backend.models import PropertyDefinition

        self._enable_property_access_control()

        other_user = self._create_user("other@posthog.com")

        _create_person(
            team_id=self.team.pk,
            distinct_ids=["p1"],
            properties={"email": "secret@example.com", "name": "Test User"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:01Z",
            properties={"public_field": "visible"},
        )
        flush_persons_and_events()

        prop_def = PropertyDefinition.objects.create(
            team=self.team,
            name="email",
            type=PropertyDefinition.Type.PERSON,
        )
        # default: no access
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.NONE.value,
        )
        # self.user gets read_write override
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.READ_WRITE.value,
            organization_member=self.organization_membership,
        )

        query = EventsQuery(select=["person"], after="2020-01-10")

        # run as unrestricted user first — results get cached
        runner_unrestricted = EventsQueryRunner(query=query, team=self.team, user=self.user)
        response_unrestricted = runner_unrestricted.run()
        assert isinstance(response_unrestricted, CachedEventsQueryResponse)
        person_unrestricted = response_unrestricted.results[0][0]
        assert "email" in person_unrestricted["properties"]

        # run as restricted user — should NOT get the cached unrestricted results
        runner_restricted = EventsQueryRunner(query=query, team=self.team, user=other_user)
        response_restricted = runner_restricted.run()
        assert isinstance(response_restricted, CachedEventsQueryResponse)
        person_restricted = response_restricted.results[0][0]
        assert "email" not in person_restricted["properties"]
