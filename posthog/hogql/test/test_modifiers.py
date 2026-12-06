from datetime import UTC, datetime
from typing import NamedTuple

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings

from parameterized import parameterized

from posthog.schema import HogQLQueryModifiers, MaterializationMode, PersonsArgMaxVersion, PersonsOnEventsMode

from posthog.hogql.errors import QueryError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.test.utils import json_dynamic_read_sql

from products.cohorts.backend.models.cohort import Cohort


class TestModifiers(BaseTest):
    def _expected_browser_select(self, materialization_mode: MaterializationMode) -> str:
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            column = json_dynamic_read_sql("events.properties", ["$browser"])
            source = "events_json AS events"
            return f"SELECT {column} AS `$browser` FROM {source}"
        elif materialization_mode == MaterializationMode.DISABLED:
            return (
                "SELECT replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(events.properties, %(hogql_val_0)s), ''), "
                "'null'), '^\"|\"$', '') AS `$browser` FROM events"
            )
        else:
            column = "events.`mat_$browser`"
            source = "events"

        if materialization_mode == MaterializationMode.LEGACY_NULL_AS_STRING:
            expression = f"nullIf({column}, '')"
        else:
            expression = f"nullIf(nullIf({column}, ''), 'null')"

        return f"SELECT {expression} AS `$browser` FROM {source}"

    def _expected_events_person_properties_column(self) -> str:
        if settings.CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            # Whole-blob person_properties reads are reconstructed from the JSON column; assert the
            # reconstruction reads the on-events column rather than pinning the full expression.
            return "JSONExtractKeysAndValuesRaw(toJSONString(events.person_properties))"
        return "events.person_properties AS properties"

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_create_default_modifiers_for_team_init(self):
        assert self.team.person_on_events_mode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED
        modifiers = create_default_modifiers_for_team(self.team)
        # The default is not None! It's explicitly `PERSON_ID_OVERRIDE_PROPERTIES_JOINED`
        assert modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED
        modifiers = create_default_modifiers_for_team(
            self.team,
            HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS),
        )
        assert modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS
        modifiers = create_default_modifiers_for_team(
            self.team,
            HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS),
        )
        assert modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS

    @parameterized.expand(
        [
            (modifier, flag_key, explicit, flag, expected)
            for modifier, flag_key in [
                ("materializeRepeatedCTEs", "hogql-materialize-repeated-ctes"),
                ("optimizeCrossJoins", "hogql-optimize-cross-joins"),
            ]
            for explicit, flag, expected in [(None, False, None), (None, True, True), (False, True, False)]
        ]
    )
    def test_flagged_rollout_respects_explicit_kill_switch(
        self, modifier: str, flag_key: str, explicit: bool | None, flag: bool, expected: bool | None
    ) -> None:
        with (
            patch("posthog.hogql.modifiers.is_cloud", return_value=True),
            patch(
                "posthog.ph_client.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == flag_key and flag,
            ),
        ):
            modifiers = create_default_modifiers_for_team(self.team, HogQLQueryModifiers(**{modifier: explicit}))
        assert getattr(modifiers, modifier) is expected

    @parameterized.expand(
        [
            ("new_org", datetime(2026, 11, 3, tzinfo=UTC), True, "US", True, None, None, "v3"),
            ("new_org_stored_auto", datetime(2026, 12, 1, tzinfo=UTC), True, "US", True, "auto", None, "v3"),
            ("org_before_cutoff", datetime(2026, 11, 2, tzinfo=UTC), True, "US", True, None, None, "auto"),
            (
                "project_moved_from_an_older_org",
                datetime(2026, 12, 1, tzinfo=UTC),
                True,
                "US",
                True,
                None,
                None,
                "auto",
                datetime(2026, 9, 30, tzinfo=UTC),
            ),
            ("team_pins_v2", datetime(2026, 12, 1, tzinfo=UTC), True, "US", True, "v2", None, "v2"),
            ("query_pins_v2", datetime(2026, 12, 1, tzinfo=UTC), True, "US", True, None, "v2", "v2"),
            ("query_auto_keeps_the_team_v2", datetime(2026, 12, 1, tzinfo=UTC), True, "US", True, "v2", "auto", "v2"),
            ("flag_off", datetime(2026, 12, 1, tzinfo=UTC), False, "US", True, None, None, "auto"),
            ("region_without_coverage", datetime(2026, 12, 1, tzinfo=UTC), True, "EU", True, None, None, "auto"),
            ("self_hosted", datetime(2026, 12, 1, tzinfo=UTC), True, None, False, None, None, "auto"),
            *[
                (
                    f"rollout_{name}",
                    datetime(2024, 1, 1, tzinfo=UTC),
                    False,
                    region,
                    True,
                    team_version,
                    None,
                    expected,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    True,
                    reads_from,
                )
                for name, region, team_version, reads_from, expected in [
                    ("range_unknown", "US", None, None, "auto"),
                    ("range_inside_coverage", "US", None, datetime(2026, 11, 20, tzinfo=UTC), "v3"),
                    ("range_from_the_coverage_start", "US", None, datetime(2026, 10, 1, tzinfo=UTC), "auto"),
                    ("range_before_coverage", "US", None, datetime(2026, 9, 1, tzinfo=UTC), "auto"),
                    ("team_pins_v2", "US", "v2", datetime(2026, 11, 20, tzinfo=UTC), "v2"),
                    ("region_without_coverage", "EU", None, datetime(2026, 11, 20, tzinfo=UTC), "auto"),
                ]
            ],
            *[
                (
                    name,
                    datetime(2024, 1, 1, tzinfo=UTC),
                    False,
                    region,
                    True,
                    team_version,
                    None,
                    expected,
                    team_created_at,
                    rollout_on,
                    reads_from,
                    sql_api_warehouse_on,
                )
                for name, region, team_created_at, team_version, rollout_on, sql_api_warehouse_on, reads_from, expected in [
                    (
                        "sql_api_warehouse_project_from_the_coverage",
                        "US",
                        datetime(2026, 10, 1, tzinfo=UTC),
                        None,
                        False,
                        True,
                        None,
                        "v3",
                    ),
                    (
                        "sql_api_warehouse_project_before_the_coverage",
                        "US",
                        datetime(2026, 9, 30, tzinfo=UTC),
                        None,
                        True,
                        True,
                        None,
                        "auto",
                    ),
                    (
                        "sql_api_warehouse_team_pins_v2",
                        "US",
                        datetime(2026, 10, 15, tzinfo=UTC),
                        "v2",
                        False,
                        True,
                        None,
                        "v2",
                    ),
                    (
                        "sql_api_warehouse_region_without_coverage",
                        "EU",
                        datetime(2026, 10, 15, tzinfo=UTC),
                        None,
                        False,
                        True,
                        None,
                        "auto",
                    ),
                    (
                        "rollout_without_sql_api_warehouse_range_unknown",
                        "US",
                        datetime(2026, 10, 15, tzinfo=UTC),
                        None,
                        True,
                        False,
                        None,
                        "auto",
                    ),
                    (
                        "rollout_without_sql_api_warehouse_range_known",
                        "US",
                        datetime(2026, 10, 15, tzinfo=UTC),
                        None,
                        True,
                        False,
                        datetime(2026, 10, 20, tzinfo=UTC),
                        "v3",
                    ),
                ]
            ],
        ]
    )
    def test_auto_session_table_version_resolution(
        self,
        _name: str,
        org_created_at: datetime,
        flag_on: bool,
        region: str | None,
        cloud: bool,
        team_version: str | None,
        query_version: str | None,
        expected: str,
        team_created_at: datetime = datetime(2026, 12, 1, tzinfo=UTC),
        rollout_on: bool = False,
        reads_from: datetime | None = None,
        sql_api_warehouse_on: bool = False,
    ) -> None:
        self.organization.created_at = org_created_at
        self.organization.save()
        self.team.created_at = team_created_at
        self.team.save()
        if team_version:
            self.team.modifiers = {"sessionTableVersion": team_version}
            self.team.save()

        with (
            patch("posthog.hogql.modifiers.is_cloud", return_value=cloud),
            patch(
                "posthog.ph_client.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: {
                    "sessions-v3-new-orgs": flag_on,
                    "sessions-v3-rollout": rollout_on,
                    "sessions-v3-sql-api-warehouse": sql_api_warehouse_on,
                }.get(key, False),
            ),
            override_settings(CLOUD_DEPLOYMENT=region),
        ):
            modifiers = create_default_modifiers_for_team(
                self.team, HogQLQueryModifiers(sessionTableVersion=query_version), sessions_reads_from=reads_from
            )

        assert modifiers.sessionTableVersion == expected

    @parameterized.expand(
        [
            ("lazy_join_on_a_v2_only_field", "SELECT session.$vitals_lcp FROM events", None, False),
            ("sessions_table_v2_only_field", "SELECT $page_screen_autocapture_count_up_to FROM sessions", None, False),
            ("no_v2_only_field", "SELECT session.$entry_pathname FROM events", None, True),
            ("team_stores_v3", "SELECT session.$vitals_lcp FROM events", "v3", None),
        ]
    )
    def test_query_on_a_v2_only_session_field_falls_back_to_v2_for_new_orgs(
        self, _name: str, query: str, team_version: str | None, reads_v3: bool | None
    ) -> None:
        self.organization.created_at = datetime(2026, 12, 1, tzinfo=UTC)
        self.organization.save()
        self.team.created_at = datetime(2026, 12, 1, tzinfo=UTC)
        self.team.modifiers = {"sessionTableVersion": team_version} if team_version else None
        self.team.save()

        with (
            patch("posthog.hogql.modifiers.is_cloud", return_value=True),
            patch(
                "posthog.ph_client.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == "sessions-v3-new-orgs",
            ),
            override_settings(CLOUD_DEPLOYMENT="US"),
        ):
            if reads_v3 is None:
                with self.assertRaises(QueryError):
                    execute_hogql_query(query, team=self.team)
                return
            response = execute_hogql_query(query, team=self.team)

        assert ("raw_sessions_v3" in (response.clickhouse or "")) is reads_v3

    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_team_modifiers_override(self):
        assert self.team.modifiers is None
        modifiers = create_default_modifiers_for_team(self.team)
        assert modifiers.personsOnEventsMode == self.team.default_modifiers["personsOnEventsMode"]
        assert (
            modifiers.personsOnEventsMode
            == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED  # the default mode
        )

        self.team.modifiers = {"personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS}
        self.team.save()
        modifiers = create_default_modifiers_for_team(self.team)
        assert modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
        assert (
            self.team.default_modifiers["personsOnEventsMode"]
            == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED  # no change here
        )

        # A modifier removed from the schema can stay stored on a project.
        self.team.modifiers = {
            "personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
            "useNewEventsCluster": True,
        }
        self.team.save()
        modifiers = create_default_modifiers_for_team(self.team)
        assert modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS

    def test_unparseable_custom_bot_definitions_are_dropped(self):
        # modifiers is hand-editable JSON (e.g. Django admin), so an entry that is not a rule object
        # can reach here. It has to be dropped, not kept — a non-dict entry would otherwise crash
        # every classification query when compile_definitions reads its fields.
        self.team.modifiers = {
            "customBotDefinitions": [
                "not-a-rule",
                {"pattern": "no name so invalid"},
                {
                    "id": "1",
                    "name": "Acme",
                    "combiner": "AND",
                    "items": [{"id": "c1", "key": "$raw_user_agent", "pattern": "AcmeBot", "matcher": "contains"}],
                },
            ]
        }
        self.team.save()

        modifiers = create_default_modifiers_for_team(self.team)

        assert modifiers.customBotDefinitions is not None
        assert [d.name for d in modifiers.customBotDefinitions] == ["Acme"]

    @patch(
        # _person_on_events_person_id_override_properties_on_events is normally determined by feature flag
        "posthog.models.team.Team._person_on_events_person_id_override_properties_on_events",
        True,
    )
    def test_modifiers_persons_on_events_default_is_based_on_team_property(self):
        assert self.team.modifiers is None
        modifiers = create_default_modifiers_for_team(self.team)
        assert self.team.person_on_events_mode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
        assert modifiers.personsOnEventsMode == self.team.default_modifiers["personsOnEventsMode"]
        assert modifiers.personsOnEventsMode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS

    def test_modifiers_persons_on_events_mode_person_id_override_properties_on_events(self):
        query = "SELECT event, person_id FROM events"

        # Control
        response = execute_hogql_query(
            query,
            team=self.team,
            modifiers=HogQLQueryModifiers(personsOnEventsMode=PersonsOnEventsMode.DISABLED),
        )
        assert response.clickhouse is not None
        assert " JOIN " in response.clickhouse

        # Test
        response = execute_hogql_query(
            query,
            team=self.team,
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS
            ),
        )
        assert response.clickhouse is not None
        assert " JOIN " not in response.clickhouse

    def test_modifiers_persons_on_events_mode_mapping(self):
        query = "SELECT event, person.id, person.properties, person.created_at FROM events"

        class TestCase(NamedTuple):
            mode: PersonsOnEventsMode
            expected_columns: list[str]
            other_expected_values: list[str] = []

        test_cases: list[TestCase] = [
            TestCase(
                PersonsOnEventsMode.DISABLED,
                [
                    "events.event AS event",
                    "events__pdi__person.id AS id",
                    "events__pdi__person.properties AS properties",
                    "events__pdi__person.created_at AS created_at",
                ],
            ),
            TestCase(
                PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS,
                [
                    "events.event AS event",
                    "events.person_id AS id",
                    self._expected_events_person_properties_column(),
                    "toTimeZone(events.person_created_at, %(hogql_val_0)s) AS created_at",
                ],
            ),
            TestCase(
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
                [
                    "events.event AS event",
                    "if(not(empty(events__override.distinct_id)), events__override.person_id, events.person_id) AS id",
                    self._expected_events_person_properties_column(),
                    "toTimeZone(events.person_created_at, %(hogql_val_0)s) AS created_at",
                ],
                [
                    "events__override ON equals(events.distinct_id, events__override.distinct_id)",
                ],
            ),
            TestCase(
                PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
                [
                    "events.event AS event",
                    "events__person.id AS id",
                    "events__person.properties AS properties",
                    "events__person.created_at AS created_at",
                ],
                [
                    "events__person ON equals(if(not(empty(events__override.distinct_id)), events__override.person_id, events.person_id), events__person.id)",
                    "events__override ON equals(events.distinct_id, events__override.distinct_id)",
                ],
            ),
        ]

        for test_case in test_cases:
            clickhouse_query = execute_hogql_query(
                query,
                team=self.team,
                modifiers=HogQLQueryModifiers(personsOnEventsMode=test_case.mode),
                pretty=False,
            ).clickhouse
            assert clickhouse_query is not None
            # Columns are asserted individually: under the native-JSON schema the person_properties
            # column prints as the whole-blob reconstruction, too large to pin as one SELECT string.
            for expected_column in test_case.expected_columns:
                assert expected_column in clickhouse_query, f"PoE mode: {test_case.mode}: {expected_column}"
            for value in test_case.other_expected_values:
                assert value in clickhouse_query

    def test_modifiers_persons_argmax_version_v2(self):
        query = "SELECT * FROM persons"

        # Control (v1)
        response = execute_hogql_query(
            query,
            team=self.team,
            modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.V1),
        )
        assert response.clickhouse is not None
        assert "in(tuple(person.id, person.version)" not in response.clickhouse

        # Test (v2)
        response = execute_hogql_query(
            query,
            team=self.team,
            modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.V2),
        )
        assert response.clickhouse is not None
        assert "in(tuple(person.id, person.version)" in response.clickhouse

    def test_modifiers_persons_argmax_version_auto(self):
        # Use the v2 query when selecting properties.x
        response = execute_hogql_query(
            "SELECT id, properties.$browser, is_identified FROM persons",
            team=self.team,
            modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.AUTO),
        )
        assert response.clickhouse is not None
        assert "in(tuple(person.id, person.version)" in response.clickhouse

        # Use the v2 query when selecting properties
        response = execute_hogql_query(
            "SELECT id, properties FROM persons",
            team=self.team,
            modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.AUTO),
        )
        assert response.clickhouse is not None
        assert "in(tuple(person.id, person.version)" in response.clickhouse

        # Use the v1 query when not selecting any properties
        response = execute_hogql_query(
            "SELECT id, is_identified FROM persons",
            team=self.team,
            modifiers=HogQLQueryModifiers(personsArgMaxVersion=PersonsArgMaxVersion.AUTO),
        )
        assert response.clickhouse is not None
        assert "in(tuple(person.id, person.version)" not in response.clickhouse

    def test_modifiers_in_cohort_join(self):
        cohort = Cohort.objects.create(team=self.team, name="test")
        response = execute_hogql_query(
            f"select * from persons where id in cohort {cohort.pk}",
            team=self.team,
            modifiers=HogQLQueryModifiers(inCohortVia="subquery"),
        )
        assert response.clickhouse is not None
        assert "LEFT JOIN" not in response.clickhouse

        # Use the v1 query when not selecting any properties
        response = execute_hogql_query(
            f"select * from persons where id in cohort {cohort.pk}",
            team=self.team,
            modifiers=HogQLQueryModifiers(inCohortVia="leftjoin"),
        )
        assert response.clickhouse is not None
        assert "LEFT JOIN" in response.clickhouse

    def test_modifiers_materialization_mode(self):
        try:
            from ee.clickhouse.materialized_columns.analyze import materialize
        except ModuleNotFoundError:
            self.skipTest("EE materialized-column helpers are not available")
        materialize("events", "$browser")

        response = execute_hogql_query(
            "SELECT properties.$browser FROM events",
            team=self.team,
            modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.AUTO),
            pretty=False,
        )
        assert response.clickhouse is not None
        assert self._expected_browser_select(MaterializationMode.AUTO) in response.clickhouse

        response = execute_hogql_query(
            "SELECT properties.$browser FROM events",
            team=self.team,
            modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.LEGACY_NULL_AS_NULL),
            pretty=False,
        )
        assert response.clickhouse is not None
        assert self._expected_browser_select(MaterializationMode.LEGACY_NULL_AS_NULL) in response.clickhouse

        response = execute_hogql_query(
            "SELECT properties.$browser FROM events",
            team=self.team,
            modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.LEGACY_NULL_AS_STRING),
            pretty=False,
        )
        assert response.clickhouse is not None
        assert self._expected_browser_select(MaterializationMode.LEGACY_NULL_AS_STRING) in response.clickhouse

        response = execute_hogql_query(
            "SELECT properties.$browser FROM events",
            team=self.team,
            modifiers=HogQLQueryModifiers(materializationMode=MaterializationMode.DISABLED),
            pretty=False,
        )
        assert response.clickhouse is not None
        assert self._expected_browser_select(MaterializationMode.DISABLED) in response.clickhouse

    def test_optimize_joined_filters(self):
        # no optimizations
        response = execute_hogql_query(
            f"select event from events where person.properties.$browser ilike '%Chrome%'",
            team=self.team,
            modifiers=HogQLQueryModifiers(
                optimizeJoinedFilters=False,
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
            ),
        )
        # "ilike" shows up once in the response
        assert response is not None
        assert response.clickhouse is not None
        assert response.clickhouse.count("ilike") == 1

        # with optimizations
        response = execute_hogql_query(
            f"select event from events where person.properties.$browser ilike '%Chrome%'",
            team=self.team,
            modifiers=HogQLQueryModifiers(
                optimizeJoinedFilters=True,
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
            ),
        )
        # "ilike" shows up twice in the response
        assert response is not None
        assert response.clickhouse is not None
        assert response.clickhouse.count("ilike") == 2

    def test_no_convert_timezone(self):
        # default to convert to timezone
        response = execute_hogql_query(
            f"select timestamp from events limit 1",
            team=self.team,
            modifiers=HogQLQueryModifiers(),
        )
        assert response is not None
        assert response.clickhouse is not None
        assert response.clickhouse.count("toTimeZone") == 1

        response = execute_hogql_query(
            f"select timestamp from events limit 1",
            team=self.team,
            modifiers=HogQLQueryModifiers(convertToProjectTimezone=False),
        )
        assert response is not None
        assert response.clickhouse is not None
        assert response.clickhouse.count("toTimeZone") == 0
