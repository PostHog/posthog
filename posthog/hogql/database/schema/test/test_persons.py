from datetime import datetime

from posthog.test.base import (
    APIBaseTest,
    ClickhouseDestroyTablesMixin,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    create_person_id_override_by_distinct_id,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import (
    ActorsQuery,
    CustomChannelCondition,
    CustomChannelField,
    CustomChannelOperator,
    CustomChannelRule,
    DateRange,
    EventsNode,
    FilterLogicalOperator,
    HogQLQueryModifiers,
    HogQLQueryResponse,
    InCohortVia,
    InsightActorsQuery,
    PersonsArgMaxVersion,
    PersonsOnEventsMode,
    TrendsQuery,
)

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.schema.persons import _is_virtual_field_requiring_join
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.property_metadata import PropertyMetadata
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.workload import Workload
from posthog.hogql_queries.actors_query_runner import ActorsQueryRunner
from posthog.models import Organization, Team
from posthog.models.person.util import create_person
from posthog.uuidt import UUIDT

from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.util import recalculate_cohortpeople
from products.product_analytics.backend.facade.queries import TrendsQueryRunner


@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))  # for persons-inner-where-optimization
class TestPersonOptimization(ClickhouseTestMixin, APIBaseTest):
    """
    Mostly tests for the optimization of pre-filtering before aggregating. See https://github.com/PostHog/posthog/pull/25604
    """

    def setUp(self):
        super().setUp()
        self.first_person = _create_person(
            team_id=self.team.pk,
            distinct_ids=["1"],
            properties={"$some_prop": "something", "$another_prop": "something1"},
            created_at=datetime(2024, 1, 1, 12),
        )
        self.second_person = _create_person(
            team_id=self.team.pk,
            properties={"$some_prop": "ifwematcholdversionsthiswillmatch", "$another_prop": "something2"},
            distinct_ids=["2"],
            version=1,
            created_at=datetime(2024, 1, 1, 13),
        )
        # update second_person with the correct prop
        create_person(
            team_id=self.team.pk,
            uuid=str(self.second_person.uuid),
            properties={"$some_prop": "something", "$another_prop": "something2"},
            created_at=datetime(2024, 1, 1, 13),
            version=2,
        )
        self.third_person = _create_person(
            team_id=self.team.pk,
            distinct_ids=["3"],
            properties={"$some_prop": "not something", "$another_prop": "something3"},
            created_at=datetime(2024, 1, 1, 14),
        )
        # deleted
        self.deleted_person = _create_person(
            team_id=self.team.pk,
            properties={"$some_prop": "ifwematcholdversionsthiswillmatch", "$another_prop": "something2"},
            distinct_ids=["deleted"],
            created_at=datetime(2024, 1, 1, 13),
            version=1,
        )
        create_person(team_id=self.team.pk, uuid=str(self.deleted_person.uuid), version=2, is_deleted=True)
        _create_event(event="$pageview", distinct_id="1", team=self.team)
        _create_event(event="$pageview", distinct_id="2", team=self.team)
        _create_event(event="$pageview", distinct_id="3", team=self.team)
        self.modifiers = create_default_modifiers_for_team(self.team)
        self.modifiers.personsOnEventsMode = PersonsOnEventsMode.DISABLED
        # self.modifiers.optimizeJoinedFilters = True
        # self.modifiers.personsArgMaxVersion = PersonsArgMaxVersion.V1

    @snapshot_clickhouse_queries
    def test_simple_filter(self):
        response = execute_hogql_query(
            parse_select("select id, properties from persons where properties.$some_prop = 'something'"),
            self.team,
            modifiers=self.modifiers,
        )
        assert len(response.results) == 2
        assert response.clickhouse
        self.assertIn("where_optimization", response.clickhouse)
        self.assertNotIn("in(tuple(person.id, person.version)", response.clickhouse)
        self.assertIn("multiSearchAny(where_optimization.properties, [%(hogql_val_1)s])", response.clickhouse)

    PREFILTER_PERSONS = [
        ("escaped", {"$some_prop": 'some"thing'}),
        ("non_ascii", {"$some_prop": "sömething"}),
        ("other_key", {"$some_prop": "chrome", "$another_prop": "something"}),
    ]

    def _create_prefilter_persons(self) -> dict[str, str]:
        uuids = {}
        for name, properties in self.PREFILTER_PERSONS:
            person = _create_person(
                team_id=self.team.pk,
                distinct_ids=[name],
                properties=properties,
                created_at=datetime(2024, 1, 1, 15),
            )
            uuids[name] = str(person.uuid)
        return uuids

    @parameterized.expand(
        [
            ("eq", "properties.$some_prop = 'something'", "[%(hogql_val_1)s]", ["first", "second"]),
            (
                "in_list",
                "properties.$some_prop in ('something', 'other')",
                "[%(hogql_val_1)s, %(hogql_val_2)s]",
                ["first", "second"],
            ),
            # The unbacked read strips the outer quotes off JSONExtractRaw without unescaping, so the stored value
            # compares as `some\"thing` and matches nothing. Pre-existing, and the same with or without the pre-check.
            ("quoted_value", """properties.$some_prop = 'some"thing'""", None, []),
            ("non_ascii_value", "properties.$some_prop = 'sömething'", None, ["non_ascii"]),
            (
                "is_not",
                "properties.$some_prop != 'something'",
                None,
                ["third", "escaped", "non_ascii", "other_key"],
            ),
        ]
    )
    def test_json_substring_prefilter(
        self, _name: str, where: str, expected_values: str | None, expected_persons: list[str]
    ):
        person_uuids = {
            "first": str(self.first_person.uuid),
            "second": str(self.second_person.uuid),
            "third": str(self.third_person.uuid),
            **self._create_prefilter_persons(),
        }
        response = execute_hogql_query(
            parse_select(f"select id from persons where {where}"),
            self.team,
            modifiers=self.modifiers,
        )
        assert response.clickhouse
        if expected_values is None:
            self.assertNotIn("multiSearchAny", response.clickhouse)
        else:
            self.assertIn(f"multiSearchAny(where_optimization.properties, {expected_values})", response.clickhouse)
        assert {str(row[0]) for row in response.results} == {person_uuids[name] for name in expected_persons}

    # ClickHouse rejects a multiSearchAny call with more than 255 needles against a nonconstant haystack
    # ("passed 256, should be at most 255"), which failed the whole query rather than only the pre-check.
    @parameterized.expand([("at_needle_limit", 255, True), ("past_needle_limit", 256, False)])
    def test_json_substring_prefilter_needle_limit(self, _name: str, value_count: int, prefiltered: bool):
        values = ", ".join(f"'needle_{i}'" for i in range(value_count))
        response = execute_hogql_query(
            parse_select(f"select id from persons where properties.$some_prop in ({values})"),
            self.team,
            modifiers=self.modifiers,
        )
        assert response.clickhouse
        assert ("multiSearchAny" in response.clickhouse) is prefiltered

    @snapshot_clickhouse_queries
    def test_joins_are_left_alone_for_now(self):
        response = execute_hogql_query(
            parse_select("select uuid from events where person.properties.$some_prop = 'something'"),
            self.team,
            modifiers=self.modifiers,
        )
        assert len(response.results) == 2
        assert response.clickhouse
        self.assertIn("in(tuple(person.id, person.version)", response.clickhouse)
        self.assertNotIn("where_optimization", response.clickhouse)

    def test_person_modal_not_optimized_yet(self):
        source_query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            dateRange=DateRange(date_from="2024-01-01", date_to="2024-01-07"),
            # breakdownFilter=BreakdownFilter(breakdown="$", breakdown_type=BreakdownType.PERSON),
        )
        insight_actors_query = InsightActorsQuery(
            source=source_query,
            day="2024-01-01",
            modifiers=self.modifiers,
        )
        actors_query = ActorsQuery(
            source=insight_actors_query,
            offset=0,
            select=[
                "actor",
                "created_at",
                "event_count",
                # "matched_recordings",
            ],
            orderBy=["event_count DESC"],
            modifiers=self.modifiers,
        )
        query_runner = ActorsQueryRunner(query=actors_query, team=self.team)
        response = execute_hogql_query(query_runner.to_query(), self.team, modifiers=self.modifiers)
        assert response.clickhouse
        self.assertNotIn("where_optimization", response.clickhouse)

    @snapshot_clickhouse_queries
    def test_order_by_limit_transferred(self):
        response = execute_hogql_query(
            parse_select(
                "select id, properties from persons where properties.$some_prop = 'something' ORDER BY created_at DESC LIMIT 2"
            ),
            self.team,
            modifiers=self.modifiers,
        )
        assert len(response.results) == 2
        assert response.clickhouse
        self.assertIn("where_optimization", response.clickhouse)
        self.assertNotIn("in(tuple(person.id, person.version)", response.clickhouse)


IN_WINDOW = datetime(2024, 1, 2, 12)
BEFORE_WINDOW = datetime(2023, 12, 15, 12)
WINDOW_AND_PAID = "timestamp >= '2024-01-01' AND timestamp < '2024-01-03' AND person.properties.plan = 'paid'"


def _persons_semi_join(clickhouse: str) -> str:
    sql = " ".join(clickhouse.split())
    end = sql.index(" AS events__person ON")
    # The last events scan before the persons alias is the semi-join.
    return sql[sql.rindex("FROM events", 0, end) : end]


class TestPersonIdPushdown(ClickhouseDestroyTablesMixin, ClickhouseTestMixin, APIBaseTest):
    # The no_where case reads every event of the team, so rows left by earlier tests break it.
    FIXTURE = [
        ("in_window_paid", "paid_in_window", "paid", IN_WINDOW),
        ("in_window_free", "free_in_window", "free", IN_WINDOW),
        ("before_window_paid", "paid_before_window", "paid", BEFORE_WINDOW),
        ("before_window_free", "free_before_window", "free", BEFORE_WINDOW),
        # Only the override-corrected person_id gives in_window_merged the paid plan.
        ("in_window_merged", "merged_from", "free", IN_WINDOW),
        ("before_window_merge_target", "merged_to", "paid", BEFORE_WINDOW),
    ]

    def setUp(self):
        super().setUp()
        for event, distinct_id, plan, timestamp in self.FIXTURE:
            _create_person(team_id=self.team.pk, distinct_ids=[distinct_id], properties={"plan": plan})
            _create_event(event=event, distinct_id=distinct_id, team=self.team, timestamp=timestamp)
        create_person_id_override_by_distinct_id("merged_from", "merged_to", self.team.pk)

    def _execute(self, where: str | None, mode: PersonsOnEventsMode, pushdown: bool) -> HogQLQueryResponse:
        where_clause = f"WHERE {where}" if where else ""
        return execute_hogql_query(
            f"SELECT event, person.properties.plan FROM events {where_clause} ORDER BY event",
            self.team,
            modifiers=HogQLQueryModifiers(personsOnEventsMode=mode, personIdPushdown=pushdown),
        )

    @parameterized.expand(
        [
            (
                "window_and_person_property",
                WINDOW_AND_PAID,
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
                {"in_window_paid", "in_window_merged"},
            ),
            (
                "or_mixing_window_and_person_property",
                "timestamp < '2024-01-03' AND (timestamp >= '2024-01-01' OR person.properties.plan = 'paid')",
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
                {
                    "in_window_paid",
                    "in_window_free",
                    "in_window_merged",
                    "before_window_paid",
                    "before_window_merge_target",
                },
            ),
            (
                "person_property_alone",
                "person.properties.plan = 'paid'",
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
                {"in_window_paid", "in_window_merged", "before_window_paid", "before_window_merge_target"},
            ),
            (
                "no_where",
                None,
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
                {event for event, *_ in FIXTURE},
            ),
            (
                "disabled_mode_window_and_person_property",
                WINDOW_AND_PAID,
                PersonsOnEventsMode.DISABLED,
                {"in_window_paid"},
            ),
        ]
    )
    def test_pushdown_returns_same_rows_as_without(
        self, _name: str, where: str | None, mode: PersonsOnEventsMode, expected_events: set[str]
    ):
        without_pushdown = self._execute(where, mode, pushdown=False).results

        with_pushdown = self._execute(where, mode, pushdown=True).results

        assert {row[0] for row in without_pushdown} == expected_events
        assert with_pushdown == without_pushdown

    def test_pushdown_restricts_persons_subquery_to_events_in_window(self):
        response = self._execute(
            WINDOW_AND_PAID, PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED, pushdown=True
        )

        assert response.clickhouse is not None
        assert "timestamp" in _persons_semi_join(response.clickhouse)
        self.assertQueryMatchesSnapshot(response.clickhouse)


class TestPersonIdPushdownPrinting(APIBaseTest):
    def _print(self, query: str) -> str:
        context = HogQLContext(
            team_id=self.team.pk,
            team=self.team,
            enable_select_queries=True,
            modifiers=create_default_modifiers_for_team(
                self.team,
                HogQLQueryModifiers(
                    personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED, personIdPushdown=True
                ),
            ),
        )
        sql, _ = prepare_and_print_ast(parse_select(query), context, dialect="clickhouse")
        return sql

    @parameterized.expand(
        [
            ("aliased_from", "FROM events AS e WHERE e.timestamp >= '2024-01-01'", True),
            ("event_property_term", "FROM events WHERE properties.$host != 'localhost'", True),
            ("rand_term", "FROM events WHERE (timestamp >= '2024-01-01' OR rand() = 0)", False),
            (
                "block_position_term",
                "FROM events WHERE (timestamp >= '2024-01-01' OR rowNumberInAllBlocks() < 100)",
                False,
            ),
        ]
    )
    def test_pushdown_copies_only_terms_that_evaluate_the_same_in_the_subquery(
        self, _name: str, from_where: str, pushed: bool
    ):
        sql = self._print(f"SELECT event {from_where} AND person.properties.plan = 'paid'")

        assert ("SELECT DISTINCT" in " ".join(sql.split())) == pushed

    @parameterized.expand(
        [
            ("relative_sample", "SAMPLE 1/2 OFFSET 1/2", True),
            ("absolute_sample", "SAMPLE 10000", False),
        ]
    )
    def test_pushdown_copies_only_a_relative_sample(self, _name: str, sample: str, copied: bool):
        sql = self._print(
            f"SELECT event FROM events {sample} WHERE timestamp >= '2024-01-01' AND person.properties.plan = 'paid'"
        )

        assert (sample in _persons_semi_join(sql)) == copied


class TestPersonFilterPushdownPrinting(SimpleTestCase):
    @parameterized.expand([("ASC",), ("DESC",)])
    def test_bounded_person_sample_filters_before_deduplication(self, order: str) -> None:
        context = HogQLContext(
            team_id=1,
            team=Team(id=1, organization=Organization()),
            database=Database(),
            enable_select_queries=True,
            use_new_events_schema=False,
            apply_events_retention_floor=False,
            modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.V2),
            restricted_properties=set(),
        )
        query = parse_select(
            f"""
            SELECT id, properties FROM persons
            WHERE properties.email IS NOT NULL
                AND id IN (SELECT id FROM raw_persons ORDER BY id {order} LIMIT 10000)
            ORDER BY id LIMIT 25
            """
        )
        with patch("posthog.hogql.transforms.property_types.load_property_metadata", return_value=PropertyMetadata()):
            sql, _ = prepare_and_print_ast(query, context, dialect="clickhouse")

        _, _, where_optimization = sql.partition("FROM person AS where_optimization")
        self.assertIn(f"{order} LIMIT 10000", where_optimization.partition("GROUP BY")[0])


class TestPersonsV2LimitPushDown(ClickhouseTestMixin, APIBaseTest):
    """Tests for the V2 argmax ORDER BY / LIMIT push-down into the inner subquery.

    The optimization pushes ORDER BY + LIMIT into the inner deduplication
    subquery so ClickHouse doesn't have to deduplicate every person.
    It is only safe when there's no outer WHERE that would filter rows
    after the inner query -- otherwise the LIMIT excludes valid rows
    before the filter runs.
    """

    def _v2_modifiers(self) -> HogQLQueryModifiers:
        modifiers = create_default_modifiers_for_team(self.team)
        modifiers.personsArgMaxVersion = PersonsArgMaxVersion.V2
        modifiers.personsOnEventsMode = PersonsOnEventsMode.DISABLED
        return modifiers

    @snapshot_clickhouse_queries
    def test_v2_order_by_and_limit_pushed_down(self):
        """ORDER BY + LIMIT are pushed into the inner subquery when there's no WHERE."""
        _create_person(team_id=self.team.pk, distinct_ids=["p1"], properties={"$some_prop": "a"})
        _create_person(team_id=self.team.pk, distinct_ids=["p2"], properties={"$some_prop": "b"})
        flush_persons_and_events()

        response = execute_hogql_query(
            parse_select("SELECT id, properties.$some_prop FROM persons ORDER BY created_at DESC LIMIT 2"),
            self.team,
            modifiers=self._v2_modifiers(),
        )
        assert response.clickhouse is not None
        assert "in(tuple(person.id, person.version)" in response.clickhouse
        # LIMIT is pushed into the inner subquery
        assert "LIMIT 3" in response.clickhouse
        assert len(response.results) == 2

    @snapshot_clickhouse_queries
    def test_v2_cohort_where_does_not_push_limit_down(self):
        """When there's an outer WHERE (e.g. a cohort filter), ORDER BY and LIMIT
        must not be pushed into the inner subquery. Otherwise the inner LIMIT
        restricts the person set before the cohort filter runs, and valid
        cohort members get excluded."""
        random_uuid = f"RANDOM_TEST_ID::{UUIDT()}"
        cohort_prop_value = f"cohort_match_{random_uuid}"
        _create_person(
            properties={"email": "cohort_member@example.com", "cohort_marker": cohort_prop_value},
            team=self.team,
            distinct_ids=[f"cohort_member_{random_uuid}"],
            is_identified=True,
        )
        for i in range(10):
            _create_person(
                properties={"email": f"user{i}@example.com", "cohort_marker": "no_match"},
                team=self.team,
                distinct_ids=[f"non_cohort_{i}_{random_uuid}"],
                is_identified=True,
            )
        sync_execute("OPTIMIZE TABLE person FINAL")
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "cohort_marker", "value": cohort_prop_value, "type": "person"}]}],
        )
        recalculate_cohortpeople(cohort, pending_version=0, initiating_user_id=None)

        modifiers = self._v2_modifiers()
        modifiers.inCohortVia = InCohortVia.LEFTJOIN_CONJOINED

        response = execute_hogql_query(
            f"SELECT id, properties.email FROM persons WHERE id IN COHORT {cohort.pk} ORDER BY created_at DESC LIMIT 3",
            self.team,
            modifiers=modifiers,
            pretty=False,
        )
        assert response.clickhouse is not None
        # V2 path is used but LIMIT is NOT pushed into the inner subquery
        assert "in(tuple(person.id, person.version)" in response.clickhouse
        # The inner GROUP BY subquery should have no LIMIT
        assert "LIMIT 4" not in response.clickhouse
        # The cohort member is correctly returned
        assert len(response.results) == 1
        assert response.results[0][1] == "cohort_member@example.com"

    @parameterized.expand(
        [
            # (name, query, LIMIT that a wrongly pushed-down limit+offset+1 would print in the inner subquery)
            ("aggregate", "SELECT count() FROM persons", "LIMIT 101"),
            ("distinct", "SELECT DISTINCT is_identified FROM persons LIMIT 2", "LIMIT 3"),
            ("window", "SELECT id, count() OVER () FROM persons LIMIT 10", "LIMIT 11"),
            # HAVING acts as a post-dedup filter, like the WHERE case test_v2_cohort_where covers.
            ("having", "SELECT id FROM persons HAVING is_identified = 0 LIMIT 5", "LIMIT 6"),
        ]
    )
    @snapshot_clickhouse_queries
    def test_v2_full_row_set_selects_do_not_push_limit_down(self, _name, query, pushed_down_limit):
        response = execute_hogql_query(query, self.team, modifiers=self._v2_modifiers(), pretty=False)
        assert response.clickhouse is not None
        assert "in(tuple(person.id, person.version)" in response.clickhouse
        assert pushed_down_limit not in response.clickhouse

    @parameterized.expand(
        [
            # (name, query, pin v2 modifiers, index of the total in the result row)
            ("count_v2", "SELECT count() FROM persons LIMIT 1", True, 0),
            ("count_default", "SELECT count() FROM persons LIMIT 1", False, 0),
            ("window_total_v2", "SELECT id, count() OVER () AS total FROM persons LIMIT 1", True, 1),
        ]
    )
    def test_totals_over_persons_are_not_capped_by_limit(self, _name, query, pin_v2, result_index):
        for i in range(3):
            _create_person(team_id=self.team.pk, distinct_ids=[f"count_person_{i}"])
        flush_persons_and_events()

        response = execute_hogql_query(
            query,
            self.team,
            modifiers=self._v2_modifiers() if pin_v2 else None,
            pretty=False,
        )
        assert response.results[0][result_index] == 3

    @parameterized.expand([("inner", "INNER JOIN"), ("right", "RIGHT JOIN")])
    def test_join_matches_are_not_capped_by_limit(self, _name: str, join_type: str) -> None:
        for i in range(4):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"join_person_{i}"],
                properties={"join_key": str(i)},
                created_at=datetime(2024, 1, 1, 12 + i),
            )
        flush_persons_and_events()

        response = execute_hogql_query(
            f"""
            SELECT persons.properties.join_key
            FROM persons {join_type} (SELECT '0' AS join_key) AS matches
                ON persons.properties.join_key = matches.join_key
            ORDER BY persons.created_at DESC
            LIMIT 1
            """,
            self.team,
            modifiers=self._v2_modifiers(),
            workload=Workload.ONLINE,
        )
        assert response.results == [("0",)]


class TestPersons(ClickhouseTestMixin, APIBaseTest):
    person_properties = {"$initial_referring_domain": "https://google.com"}
    poe_properties = {"$initial_referring_domain": "https://facebook.com", "$initial_utm_medium": "cpc"}

    channel_type_virt_person_result = "Organic Search"
    channel_type_virt_poe_result = "Paid Social"

    custom_channel_type_rules = [
        CustomChannelRule(
            channel_type="Custom Search",
            id="0",
            combiner=FilterLogicalOperator.OR_,
            items=[
                CustomChannelCondition(
                    id="0",
                    key=CustomChannelField.REFERRING_DOMAIN,
                    op=CustomChannelOperator.EXACT,
                    value="https://google.com",
                )
            ],
        ),
        CustomChannelRule(
            channel_type="Custom Social",
            id="0",
            combiner=FilterLogicalOperator.OR_,
            items=[
                CustomChannelCondition(
                    id="0",
                    key=CustomChannelField.REFERRING_DOMAIN,
                    op=CustomChannelOperator.EXACT,
                    value="https://facebook.com",
                )
            ],
        ),
    ]

    def setUp(self):
        super().setUp()
        self.person = _create_person(
            team_id=self.team.pk,
            distinct_ids=["1"],
            properties=self.person_properties,
            created_at=datetime(2025, 5, 28, 12),
        )
        _create_event(
            distinct_id="1",
            event="$pageview",
            person_properties=self.poe_properties,
            timestamp=datetime(2025, 5, 28, 12),
            team=self.team,
        )
        flush_persons_and_events()

    def test_virtual_person_properties(self):
        response = execute_hogql_query(
            parse_select("select $virt_initial_channel_type from persons where id = {person_id}"),
            self.team,
            placeholders={"person_id": ast.Constant(value=self.person.uuid)},
        )
        assert len(response.results) == 1
        assert response.results[0][0] == self.channel_type_virt_person_result

    def test_virtual_event_person_properties(self):
        # Pin the joined mode so person.* resolves through the person table; the
        # poe and pdi variants below cover the other resolutions explicitly.
        response = execute_hogql_query(
            parse_select("select person.$virt_initial_channel_type from events where person.id = {person_id}"),
            self.team,
            placeholders={"person_id": ast.Constant(value=self.person.uuid)},
            modifiers=HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.DISABLED),
        )
        assert len(response.results) == 1
        assert response.results[0][0] == self.channel_type_virt_person_result

    def test_virtual_event_poe_properties(self):
        response = execute_hogql_query(
            parse_select("select events.poe.$virt_initial_channel_type from events where person.id = {person_id}"),
            self.team,
            placeholders={"person_id": ast.Constant(value=self.person.uuid)},
        )
        assert len(response.results) == 1
        assert response.results[0][0] == self.channel_type_virt_poe_result

    def test_virtual_event_pdi_properties(self):
        response = execute_hogql_query(
            parse_select(
                "select events.pdi.person.$virt_initial_channel_type from events where person.id = {person_id}"
            ),
            self.team,
            placeholders={"person_id": ast.Constant(value=self.person.uuid)},
        )
        assert len(response.results) == 1
        assert response.results[0][0] == self.channel_type_virt_person_result

    @parameterized.expand([e.value for e in PersonsOnEventsMode])
    def test_channel_type_virt_property_in_trend(self, mode):
        expected = (
            self.channel_type_virt_person_result
            if mode in [PersonsOnEventsMode.DISABLED, PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED]
            else self.channel_type_virt_poe_result
        )
        query = TrendsQuery(
            **{
                "kind": "TrendsQuery",
                "series": [{"kind": "EventsNode", "name": "$pageview", "event": "$pageview", "math": "total"}],
                "trendsFilter": {},
                "breakdownFilter": {"breakdowns": [{"property": "$virt_initial_channel_type", "type": "person"}]},
            },
            dateRange=DateRange(date_from="all", date_to=None),
            modifiers=HogQLQueryModifiers(personsOnEventsMode=mode),
        )
        tqr = TrendsQueryRunner(team=self.team, query=query)
        results = tqr.calculate().results
        assert results[0]["breakdown_value"] == [expected]

    @parameterized.expand([e.value for e in PersonsOnEventsMode])
    def test_channel_type_virt_property_in_trend_with_custom_rules(self, mode):
        expected = (
            "Custom Search"
            if mode in [PersonsOnEventsMode.DISABLED, PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED]
            else "Custom Social"
        )
        query = TrendsQuery(
            **{
                "kind": "TrendsQuery",
                "series": [{"kind": "EventsNode", "name": "$pageview", "event": "$pageview", "math": "total"}],
                "trendsFilter": {},
                "breakdownFilter": {"breakdowns": [{"property": "$virt_initial_channel_type", "type": "person"}]},
            },
            dateRange=DateRange(date_from="all", date_to=None),
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=mode, customChannelTypeRules=self.custom_channel_type_rules
            ),
        )
        tqr = TrendsQueryRunner(team=self.team, query=query)
        # test that it doesn't throw
        results = tqr.calculate().results
        assert results[0]["breakdown_value"] == [expected]


class TestVirtualFieldDetection(APIBaseTest):
    @parameterized.expand(
        [
            # Cases that should return True (require joins - revenue analytics fields)
            ("virt_mrr_simple", ast.Field(chain=["$virt_mrr"]), True),
            ("virt_revenue_simple", ast.Field(chain=["$virt_revenue"]), True),
            ("virt_mrr_in_function_sum", ast.Call(name="sum", args=[ast.Field(chain=["$virt_mrr"])]), True),
            ("virt_revenue_in_function_count", ast.Call(name="count", args=[ast.Field(chain=["$virt_revenue"])]), True),
            (
                "virt_mrr_in_comparison",
                ast.CompareOperation(
                    left=ast.Field(chain=["$virt_mrr"]), op=ast.CompareOperationOp.Gt, right=ast.Constant(value=100)
                ),
                True,
            ),
            ("virt_revenue_in_alias", ast.Alias(alias="revenue", expr=ast.Field(chain=["$virt_revenue"])), True),
            (
                "virt_mrr_in_arithmetic",
                ast.ArithmeticOperation(
                    left=ast.Field(chain=["$virt_mrr"]), op=ast.ArithmeticOperationOp.Add, right=ast.Constant(value=10)
                ),
                True,
            ),
            # Cases that should return False (no join required)
            ("regular_field_created_at", ast.Field(chain=["created_at"]), False),
            ("regular_field_id", ast.Field(chain=["id"]), False),
            ("regular_field_properties", ast.Field(chain=["properties"]), False),
            ("inline_virtual_channel_type", ast.Field(chain=["$virt_initial_channel_type"]), False),
            ("inline_virtual_domain_type", ast.Field(chain=["$virt_initial_referring_domain_type"]), False),
            ("unknown_virtual_field", ast.Field(chain=["$virt_unknown"]), False),
            ("non_virtual_field_with_dollar", ast.Field(chain=["$session_id"]), False),
            ("empty_chain", ast.Field(chain=[]), False),
            ("regular_function_without_virtual", ast.Call(name="sum", args=[ast.Field(chain=["id"])]), False),
            (
                "comparison_without_virtual",
                ast.CompareOperation(
                    left=ast.Field(chain=["created_at"]),
                    op=ast.CompareOperationOp.Gt,
                    right=ast.Constant(value="2024-01-01"),
                ),
                False,
            ),
            # Edge cases
            ("constant_value", ast.Constant(value=42), False),
            (
                "mixed_expression_with_virtual",
                ast.CompareOperation(
                    left=ast.Field(chain=["$virt_mrr"]),
                    op=ast.CompareOperationOp.GtEq,
                    right=ast.Constant(value=1000),
                ),
                True,
            ),
            (
                "nested_function_with_virtual",
                ast.Call(name="round", args=[ast.Call(name="sum", args=[ast.Field(chain=["$virt_revenue"])])]),
                True,
            ),
            (
                "complex_nested_no_virtual",
                ast.Call(name="round", args=[ast.Call(name="sum", args=[ast.Field(chain=["id"])])]),
                False,
            ),
        ]
    )
    def test_is_virtual_field_requiring_join(self, name: str, expr: ast.Expr, expected: bool):
        result = _is_virtual_field_requiring_join(expr)
        self.assertEqual(result, expected, f"Failed for test case: {name}")

    def test_complex_nested_expression(self):
        complex_expr = ast.CompareOperation(
            left=ast.ArithmeticOperation(
                left=ast.Field(chain=["$virt_mrr"]), op=ast.ArithmeticOperationOp.Add, right=ast.Constant(value=100)
            ),
            op=ast.CompareOperationOp.Gt,
            right=ast.ArithmeticOperation(
                left=ast.Field(chain=["created_at"]),
                op=ast.ArithmeticOperationOp.Sub,
                right=ast.Constant(value=1000),
            ),
        )

        result = _is_virtual_field_requiring_join(complex_expr)

        self.assertTrue(result, "Complex expression with virtual field should return True")

    def test_multiple_virtual_fields(self):
        expr = ast.ArithmeticOperation(
            left=ast.Field(chain=["$virt_mrr"]),
            op=ast.ArithmeticOperationOp.Add,
            right=ast.Field(chain=["$virt_revenue"]),
        )

        result = _is_virtual_field_requiring_join(expr)

        self.assertTrue(result, "Expression with multiple virtual fields should return True")

    def test_no_exception_on_malformed_ast(self):
        class MockASTNode:
            def __init__(self):
                self.unexpected_attr = "test"

        mock_node = MockASTNode()

        result = _is_virtual_field_requiring_join(mock_node)  # type: ignore
        self.assertFalse(result, "Malformed AST should return False without exception")


class TestArgMaxNonNullableSimplification(ClickhouseTestMixin, APIBaseTest):
    """`tupleElement(argMax(tuple(X), version), 1)` is simplified to `argMax(X, version)` only when X
    is non-nullable.

    The tuple() wrap is load-bearing for nullable columns: ClickHouse `argMax(x, v)` returns the
    closest *non-null* x, so over a nullable column it would return a stale earlier value instead of
    the latest one when that latest value is NULL. Every correctness test below creates a person whose
    LATEST version unsets a property and asserts the latest (NULL) value wins — which is exactly what
    breaks if the wrap is wrongly dropped (the query would return the stale earlier value instead).
    """

    def _modifiers(self) -> HogQLQueryModifiers:
        modifiers = create_default_modifiers_for_team(self.team)
        modifiers.personsOnEventsMode = PersonsOnEventsMode.DISABLED
        return modifiers

    def _person_unsetting_prop_in_latest_version(self, distinct_id: str, prop: str):
        person = _create_person(
            team_id=self.team.pk,
            distinct_ids=[distinct_id],
            properties={prop: "stale_old_value", "untouched": "keep"},
            version=1,
            created_at=datetime(2024, 1, 1, 12),
        )
        # Latest version no longer carries `prop`, so its value is NULL.
        create_person(
            team_id=self.team.pk,
            uuid=str(person.uuid),
            properties={"untouched": "keep"},
            version=2,
            created_at=datetime(2024, 1, 1, 12),
        )
        flush_persons_and_events()
        return person

    @parameterized.expand(
        [
            # (label, property, materialize_first, expected source-read marker in the SQL)
            ("json", "jsonprop", False, "JSONExtractRaw(person.properties"),
            ("materialized", "matprop", True, "pmat_matprop"),
        ]
    )
    @snapshot_clickhouse_queries
    def test_nullable_property_keeps_wrap_and_latest_null_wins(self, label, prop, materialize_first, read_marker):
        if materialize_first:
            from ee.clickhouse.materialized_columns.analyze import materialize  # noqa: PLC0415

            materialize("person", prop, is_nullable=True)
        person = self._person_unsetting_prop_in_latest_version(f"null-{label}", prop)
        response = execute_hogql_query(
            parse_select(f"SELECT properties.{prop}, properties.untouched FROM persons WHERE id = {{pid}}"),
            self.team,
            placeholders={"pid": ast.Constant(value=person.uuid)},
            modifiers=self._modifiers(),
        )
        # The latest version unset the property, so NULL must win; a dropped wrap would make argMax skip the NULL and return the stale earlier value.
        assert response.results[0][0] is None
        assert response.results[0][1] == "keep"
        # The nullable read (JSON extract or materialized column) stays wrapped.
        assert response.clickhouse is not None
        assert read_marker in response.clickhouse
        assert "tupleElement(argMax(tuple(" in response.clickhouse

    @snapshot_clickhouse_queries
    def test_non_nullable_columns_are_simplified(self):
        person = self._person_unsetting_prop_in_latest_version("nonnull-cols", "jsonprop")
        response = execute_hogql_query(
            parse_select("SELECT id, created_at FROM persons WHERE id = {pid}"),
            self.team,
            placeholders={"pid": ast.Constant(value=person.uuid)},
            modifiers=self._modifiers(),
        )
        assert response.clickhouse is not None
        # is_deleted and created_at are non-nullable -> plain argMax, no tuple()/tupleElement() wrap.
        assert "argMax(person.is_deleted, person.version)" in response.clickhouse
        assert "tupleElement(argMax(tuple(person.is_deleted" not in response.clickhouse
        assert "tupleElement(argMax(tuple(toTimeZone(person.created_at" not in response.clickhouse
        assert str(person.uuid) == str(response.results[0][0])

    @snapshot_clickhouse_queries
    def test_event_person_override_person_id_is_simplified(self):
        _create_event(event="$pageview", distinct_id="ovr", team=self.team)
        flush_persons_and_events()
        response = execute_hogql_query(
            parse_select("SELECT person_id FROM events WHERE event = '$pageview'"),
            self.team,
        )
        assert response.clickhouse is not None
        # The person-overrides subquery argMaxes a non-nullable person_id -> simplified.
        assert (
            "argMax(person_distinct_id_overrides.person_id, person_distinct_id_overrides.version)"
            in response.clickhouse
        )
        assert "tupleElement(argMax(tuple(person_distinct_id_overrides.person_id" not in response.clickhouse
