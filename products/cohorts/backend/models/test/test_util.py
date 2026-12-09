import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

import time_machine
from posthog.test.base import BaseTest, _create_event, _create_person, flush_persons_and_events
from unittest.mock import DEFAULT, MagicMock, patch

from django.db import DEFAULT_DB_ALIAS, OperationalError
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from clickhouse_driver.errors import SocketTimeoutError
from kombu.exceptions import OperationalError as KombuOperationalError
from parameterized import parameterized
from pydantic import (
    BaseModel,
    ValidationError as PydanticValidationError,
)
from rest_framework.exceptions import ValidationError as DRFValidationError

from posthog.hogql.constants import FLAG_CALLS_UNKEYED_FEATURE_READ_MAX_MEMORY_BYTES
from posthog.hogql.hogql import HogQLContext

from posthog.api.cohort import CohortFilters
from posthog.clickhouse.client import sync_execute
from posthog.errors import CHQueryErrorS3Error, InternalCHQueryError
from posthog.exceptions import (
    ClickHouseAtCapacity,
    ClickHouseEstimatedQueryExecutionTimeTooLong,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQuerySizeExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.models.event.new_events_schema import events_read_settings
from posthog.models.instance_setting import override_instance_config
from posthog.models.person.sql import INSERT_PERSON_STATIC_COHORT, PERSON_STATIC_COHORT_TABLE, REPLACE_ROW_OFFSET
from posthog.settings import CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA
from posthog.test.persons import create_person

from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
from products.cohorts.backend.models.cohort import Cohort, CohortOrEmpty, CohortPopulationMode
from products.cohorts.backend.models.util import (
    ADD_INSERT_QUORUM_SETTINGS,
    CLICKHOUSE_QUORUM_LOCKED_CODE,
    CLICKHOUSE_UNKNOWN_STATUS_OF_INSERT_CODE,
    COHORT_QUERY_TIMEOUT_SECONDS,
    COHORT_STATS_COLLECTION_DELAY_SECONDS,
    DELETE_COHORT_MEMBERS_BY_PERSON_IDS_MAX,
    ERROR_CODE_MESSAGES,
    PRUNE_DELETE_CHUNK,
    QUORUM_LOCK_RETRY_WAITS_SECONDS,
    REPLACE_INSERT_QUORUM_LOCK_RETRY_WAITS_SECONDS,
    REPLACE_INSERT_QUORUM_SETTINGS,
    REPLACE_READ_SETTINGS,
    STATIC_COHORT_READ_BACK_WAITS_SECONDS,
    CohortErrorCode,
    PopulationClaimIncomplete,
    PopulationMarkerClockSkew,
    PopulationSuperseded,
    StaticCohortQuorumLocked,
    StaticCohortReadBackIncomplete,
    _copy_static_cohort_rows_to_pg,
    _recalculate_cohortpeople_for_team,
    _recalculate_cohortpeople_for_team_hogql,
    _retry_on_clickhouse_code,
    _sanitize_query_for_cohort,
    _uuids_with_kept_rows,
    count_cohort_members,
    delete_cohort_members_by_person_ids,
    delete_failed_replace_attempt_rows,
    get_all_cohort_dependencies,
    get_friendly_error_message,
    get_nested_cohort_ids,
    get_static_cohort_size,
    insert_cohort_filter_actors_into_ch,
    insert_cohort_members,
    insert_cohort_people_into_pg,
    insert_cohort_query_actors_into_ch,
    insert_static_cohort,
    legacy_groups_to_filters,
    list_cohort_member_ids,
    mint_population_marker,
    parse_error_code,
    print_cohort_hogql_query,
    prune_members_absent_from_replace,
    prune_stale_static_cohort_rows,
    run_cohort_query,
    simplified_cohort_filter_properties,
    sort_cohorts_topologically,
    validate_actors_query_for_cohort,
)
from products.event_definitions.backend.models import PropertyDefinition
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig

MISSING_COHORT_ID = 12345


def _create_cohort(**kwargs):
    team = kwargs.pop("team")
    name = kwargs.pop("name")
    groups = kwargs.pop("groups")
    is_static = kwargs.pop("is_static", False)
    cohort = Cohort.objects.create(team=team, name=name, groups=groups, is_static=is_static)
    return cohort


class TestCohortQueryValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("time_series_trends_without_day", None, None, True),
            ("time_series_trends_with_empty_day", None, "", True),
            ("time_series_trends_with_whitespace_day", None, " ", True),
            ("time_series_trends_with_malformed_day", None, "not-a-date", True),
            ("time_series_trends_with_integer_day", None, 0, True),
            ("time_series_trends_with_day", None, "2026-07-01", False),
            ("total_value_trends_without_day", "BoldNumber", None, False),
            ("total_value_trends_with_day", "BoldNumber", "2026-07-01", True),
        ]
    )
    def test_validate_actors_query_for_cohort_requires_valid_day(
        self, _name: str, display: str | None, day: str | int | None, should_raise: bool
    ) -> None:
        insight: dict[str, Any] = {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview"}],
        }
        if display:
            insight["trendsFilter"] = {"display": display}
        source: dict[str, Any] = {"kind": "InsightActorsQuery", "source": insight}
        if day is not None:
            source["day"] = day
        query = {"kind": "ActorsQuery", "select": ["person"], "source": source}

        if should_raise:
            with self.assertRaises(DRFValidationError):
                validate_actors_query_for_cohort(query)
        else:
            validate_actors_query_for_cohort(query)


class TestRunCohortQueryStatsScheduling(SimpleTestCase):
    @override_settings(TEST=False, IN_EVAL_TESTING=False)
    @patch("products.cohorts.backend.models.util.capture_exception")
    @patch("posthog.tasks.calculate_cohort.collect_cohort_query_stats")
    def test_broker_failure_does_not_fail_calculation(
        self, mock_stats_task: MagicMock, mock_capture: MagicMock
    ) -> None:
        mock_stats_task.apply_async.side_effect = KombuOperationalError("Timeout connecting to server")
        fn = MagicMock(return_value=42)

        result, _ = run_cohort_query(fn, cohort_id=1, history=MagicMock(id=1), query="SELECT 1")

        self.assertEqual(result, 42)
        fn.assert_called_once()
        self.assertEqual(mock_stats_task.apply_async.call_count, 1)
        mock_capture.assert_called_once()

    @override_settings(TEST=False, IN_EVAL_TESTING=False)
    @patch("products.cohorts.backend.models.util.capture_exception")
    @patch("posthog.tasks.calculate_cohort.collect_cohort_query_stats")
    def test_broker_failure_after_query_returns_result(
        self, mock_stats_task: MagicMock, mock_capture: MagicMock
    ) -> None:
        delayed_task = MagicMock()
        mock_stats_task.apply_async.side_effect = [delayed_task, KombuOperationalError("Timeout connecting to server")]
        delayed_task.revoke.side_effect = KombuOperationalError("Timeout connecting to server")

        result, _ = run_cohort_query(MagicMock(return_value=42), cohort_id=1, history=MagicMock(id=1), query="SELECT 1")

        self.assertEqual(result, 42)
        self.assertEqual(
            [c.kwargs["countdown"] for c in mock_stats_task.apply_async.call_args_list],
            [
                COHORT_QUERY_TIMEOUT_SECONDS + COHORT_STATS_COLLECTION_DELAY_SECONDS,
                COHORT_STATS_COLLECTION_DELAY_SECONDS,
            ],
        )
        self.assertEqual(mock_capture.call_count, 2)


class TestLegacyGroupsToFilters(SimpleTestCase):
    @parameterized.expand(
        [
            ("person_without_operator", {"key": "email", "value": "a@example.com", "type": "person"}),
            ("cohort_in", {"key": "id", "value": 1, "type": "cohort", "operator": "in"}),
            ("cohort_not_in", {"key": "id", "value": 1, "type": "cohort", "operator": "not_in"}),
        ]
    )
    def test_converted_filters_pass_filters_validation(self, _name: str, leaf: dict[str, Any]) -> None:
        filters = legacy_groups_to_filters([{"properties": [leaf]}])

        assert filters is not None
        CohortFilters.model_validate(filters)

    @parameterized.expand(
        [
            ("in", "in", False, False),
            ("in_with_negation", "in", True, True),
            ("not_in", "not_in", False, True),
            ("not_in_with_negation", "not_in", True, True),
        ]
    )
    def test_cohort_in_and_not_in_become_negation(
        self, _name: str, operator: str, negation: bool, expected_negation: bool
    ) -> None:
        leaf_in = {"key": "id", "value": 1, "type": "cohort", "operator": operator, "negation": negation}
        filters = legacy_groups_to_filters([{"properties": [leaf_in]}])

        assert filters is not None
        leaf = filters["properties"]["values"][0]["values"][0]
        assert "operator" not in leaf
        assert leaf.get("negation", False) is expected_negation


class TestCohortUtils(BaseTest):
    def test_simplified_cohort_filter_properties_static_cohort(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["p1"],
            properties={"name": "test"},
        )
        cohort = _create_cohort(team=self.team, name="cohort1", groups=[], is_static=True)
        flush_persons_and_events()
        cohort.insert_users_by_list(["p1"])

        result = simplified_cohort_filter_properties(cohort, self.team, is_negated=False)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "key": "id",
                        "negation": False,
                        "type": "static-cohort",
                        "value": cohort.pk,
                    }
                ],
            },
        )

    def test_simplified_cohort_filter_properties_static_cohort_with_negation(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["p1"],
            properties={"name": "test"},
        )
        cohort = _create_cohort(team=self.team, name="cohort1", groups=[], is_static=True)
        flush_persons_and_events()
        cohort.insert_users_by_list(["p1"])

        result = simplified_cohort_filter_properties(cohort, self.team, is_negated=True)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "key": "id",
                        "negation": True,
                        "type": "static-cohort",
                        "value": cohort.pk,
                    }
                ],
            },
        )

    def test_simplified_cohort_filter_properties_precalculated_cohort(self):
        cohort = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        cohort.calculate_people_ch(pending_version=0)

        with self.settings(USE_PRECALCULATED_CH_COHORT_PEOPLE=True):
            result = simplified_cohort_filter_properties(cohort, self.team, is_negated=False)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "key": "id",
                        "negation": False,
                        "type": "precalculated-cohort",
                        "value": cohort.pk,
                    }
                ],
            },
        )

    def test_simplified_cohort_filter_properties_precalculated_cohort_negated(self):
        cohort = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        cohort.calculate_people_ch(pending_version=0)

        with self.settings(USE_PRECALCULATED_CH_COHORT_PEOPLE=True):
            result = simplified_cohort_filter_properties(cohort, self.team, is_negated=True)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "key": "id",
                        "negation": True,
                        "type": "precalculated-cohort",
                        "value": cohort.pk,
                    }
                ],
            },
        )

    def test_simplified_cohort_filter_properties_non_precalculated_cohort_with_behavioural_filter(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="cohortCeption",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {"key": "name", "value": "test", "type": "person"},
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_interval": "day",
                            "time_value": 8,
                            "seq_time_interval": "day",
                            "seq_time_value": 3,
                            "seq_event": "$pageview",
                            "seq_event_type": "events",
                            "value": "performed_event_sequence",
                            "type": "behavioral",
                        },
                    ],
                }
            },
        )

        cohort.calculate_people_ch(pending_version=0)

        result = simplified_cohort_filter_properties(cohort, self.team, is_negated=False)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "key": "id",
                        "negation": False,
                        "type": "cohort",
                        "value": cohort.pk,
                    }
                ],
            },
        )

        # with negation

        result = simplified_cohort_filter_properties(cohort, self.team, is_negated=True)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "key": "id",
                        "negation": True,
                        "type": "cohort",
                        "value": cohort.pk,
                    }
                ],
            },
        )

    def test_simplified_cohort_filter_properties_non_precalculated_cohort_with_cohort_filter(self):
        cohort1 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )
        cohort = Cohort.objects.create(
            team=self.team,
            name="cohortCeption",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {"key": "name", "value": "test", "type": "person"},
                        {
                            "key": "id",
                            "value": cohort1.pk,
                            "type": "cohort",
                            "negation": True,
                        },
                    ],
                }
            },
        )

        cohort.calculate_people_ch(pending_version=0)

        result = simplified_cohort_filter_properties(cohort, self.team, is_negated=False)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "type": "AND",
                        "values": [{"key": "name", "value": "test", "type": "person"}],
                    },
                    {
                        "type": "AND",
                        "values": [
                            {
                                "key": "id",
                                "value": cohort1.pk,
                                "type": "cohort",
                                "negation": True,
                            },
                        ],
                    },
                ],
            },
        )

        # with negation

        result = simplified_cohort_filter_properties(cohort, self.team, is_negated=True)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "key": "id",
                        "negation": True,
                        "type": "cohort",
                        "value": cohort.pk,
                    }
                ],
            },
        )

    def test_simplified_cohort_filter_properties_non_precalculated_cohort_with_only_person_property_filters(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="cohortCeption",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "AND",
                            "values": [{"key": "name", "value": "test", "type": "person"}],
                        },
                        {
                            "type": "OR",
                            "values": [
                                {"key": "name2", "value": "test", "type": "person"},
                                {"key": "name3", "value": "test", "type": "person"},
                            ],
                        },
                    ],
                }
            },
        )

        cohort.calculate_people_ch(pending_version=0)

        result = simplified_cohort_filter_properties(cohort, self.team, is_negated=False)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "OR",
                "values": [
                    {
                        "type": "AND",
                        "values": [{"key": "name", "value": "test", "type": "person"}],
                    },
                    {
                        "type": "OR",
                        "values": [
                            {"key": "name2", "value": "test", "type": "person"},
                            {"key": "name3", "value": "test", "type": "person"},
                        ],
                    },
                ],
            },
        )

        # with negation

        result = simplified_cohort_filter_properties(cohort, self.team, is_negated=True)

        self.assertEqual(
            result.to_dict(),
            {
                "type": "AND",
                "values": [
                    {
                        "key": "id",
                        "negation": True,
                        "type": "cohort",
                        "value": cohort.pk,
                    }
                ],
            },
        )

    def test_print_cohort_hogql_query_includes_settings(self):
        """Test that cohort queries include HogQL global settings"""
        # The settings come from the printer, so any actors-shaped cohort query reaches them.
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Actors Cohort",
            query={
                "kind": "ActorsQuery",
                "source": {"kind": "HogQLQuery", "query": "SELECT id AS actor_id FROM persons"},
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        # Generate the SQL
        sql = print_cohort_hogql_query(cohort, context, team=self.team)

        # Assert that settings are included
        self.assertIn("SETTINGS", sql)
        self.assertIn("transform_null_in=1", sql)

        # Also check for other critical settings
        self.assertIn("readonly=2", sql)
        self.assertIn("max_execution_time=1200", sql)
        self.assertIn("allow_experimental_object_type=1", sql)
        self.assertIn("optimize_min_equality_disjunction_chain_length=4294967295", sql)

    @parameterized.expand(
        [
            (
                "persons_list",
                {"kind": "ActorsQuery", "search": "example.com", "select": ["person"]},
                "example.com",
            ),
            (
                "insight_modal",
                {
                    "kind": "ActorsQuery",
                    "search": "example.com",
                    "source": {"kind": "InsightActorsQuery", "source": {"kind": "TrendsQuery", "series": []}},
                },
                None,
            ),
        ]
    )
    def test_sanitize_query_for_cohort_search_handling(self, _name, query_dict, expected_search):
        sanitized = _sanitize_query_for_cohort(query_dict)
        if expected_search is None:
            self.assertNotIn("search", sanitized)
        else:
            self.assertEqual(sanitized["search"], expected_search)

    def test_insert_cohort_from_actors_query_preserves_persons_list_search(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["match"],
            properties={"email": "user@example.com"},
        )
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["other"],
            properties={"email": "other@different.org"},
        )
        flush_persons_and_events()

        cohort = Cohort.objects.create(
            team=self.team,
            is_static=True,
            name="search cohort",
            query={"kind": "ActorsQuery", "search": "example.com"},
        )

        self.assertEqual(insert_cohort_query_actors_into_ch(cohort, team=self.team), 1)
        self.assertEqual(insert_cohort_query_actors_into_ch(cohort, team=self.team), 0)

        rows = sync_execute(
            f"SELECT count() FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
            {"team_id": self.team.id, "cohort_id": cohort.id},
        )
        self.assertEqual(rows[0][0], 1)

    @parameterized.expand(
        [
            ("append", None, 0),
            ("replace", datetime(2026, 11, 7, 12, 0, tzinfo=UTC), REPLACE_ROW_OFFSET),
        ]
    )
    def test_insert_by_query_skips_actors_without_a_person(
        self, _name: str, replace_marker: datetime | None, expected_offset: int
    ):
        from products.cohorts.backend.models.util import insert_actors_into_cohort_by_query

        cohort = Cohort.objects.create(team=self.team, name="query cohort", is_static=True)
        member = uuid.uuid4()

        written = insert_actors_into_cohort_by_query(
            cohort,
            "SELECT arrayJoin([toUUID(%(member)s), toUUID('00000000-0000-0000-0000-000000000000')]) AS actor_id",
            {"member": str(member)},
            HogQLContext(team_id=self.team.id),
            team_id=self.team.id,
            replace_marker=replace_marker,
        )

        rows = sync_execute(
            f"SELECT person_id, _offset FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
            {"team_id": self.team.id, "cohort_id": cohort.id},
        )
        self.assertEqual((written, rows), (1, [(member, expected_offset)]))

    def test_copy_to_postgres_skips_a_legacy_nil_uuid_row(self):
        cohort = Cohort.objects.create(team=self.team, name="nil uuid cohort", is_static=True)
        person = create_person(team=self.team, distinct_ids=["person"], uuid=uuid.uuid4())
        flush_persons_and_events()
        insert_static_cohort([uuid.UUID(int=0)], cohort.pk, team_id=self.team.id)

        with (
            patch("products.cohorts.backend.models.util.time.sleep"),
            self.assertRaises(StaticCohortReadBackIncomplete),
        ):
            insert_cohort_people_into_pg(cohort, team_id=self.team.id, min_rows=1)

        insert_static_cohort([person.uuid], cohort.pk, team_id=self.team.id)
        insert_cohort_people_into_pg(cohort, team_id=self.team.id, min_rows=1)

        self.assertEqual(list_cohort_member_ids(self.team.id, cohort.pk), [person.id])

    def test_recalculation_publishes_the_number_of_people_its_own_insert_wrote(self) -> None:
        # The first person matches through two distinct IDs, so the cohort query returns that person twice.
        _create_person(team_id=self.team.pk, distinct_ids=["paid_1", "paid_2"])
        _create_person(team_id=self.team.pk, distinct_ids=["paid_3"])
        _create_person(team_id=self.team.pk, distinct_ids=["free_1"])
        flush_persons_and_events()
        cohort = _create_cohort(
            team=self.team,
            name="paid",
            groups=[
                {"properties": [{"key": "distinct_id", "value": "paid_", "operator": "icontains", "type": "person"}]}
            ],
        )

        def lagging_replica(query: str, *args: object, **kwargs: object) -> object:
            reads_members = query.lstrip().startswith("SELECT") and "FROM cohortpeople" in query
            return [(0,)] if reads_members else DEFAULT

        with patch(
            "products.cohorts.backend.models.util.sync_execute", wraps=sync_execute, side_effect=lagging_replica
        ):
            cohort.calculate_people_ch(pending_version=0)

        cohort.refresh_from_db()
        self.assertEqual(cohort.count, 2)

    def test_copy_to_postgres_rereads_until_it_has_seen_the_rows_it_wrote(self):
        cohort = _create_cohort(team=self.team, name="test_cohort", groups=[], is_static=True)
        person = _create_person(team_id=self.team.id, distinct_ids=["person"], uuid=uuid.uuid4())
        flush_persons_and_events()

        # The first pass reads an empty replica. The second reads the row on a short page, which ends it.
        with (
            patch(
                "products.cohorts.backend.models.util.sync_execute",
                side_effect=[[], [(str(person.uuid), 1, 1, 0)]],
            ),
            patch("products.cohorts.backend.models.util.time.sleep"),
        ):
            insert_cohort_people_into_pg(cohort, team_id=self.team.id, min_rows=1)

        self.assertEqual(count_cohort_members(team_id=self.team.id, cohort_id=cohort.id, consistency="strong"), 1)

    def test_copy_to_postgres_fails_when_the_written_rows_never_appear(self):
        cohort = _create_cohort(team=self.team, name="test_cohort", groups=[], is_static=True)

        with (
            patch("products.cohorts.backend.models.util.sync_execute", return_value=[]),
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
            self.assertRaises(StaticCohortReadBackIncomplete),
        ):
            insert_cohort_people_into_pg(cohort, team_id=self.team.id, min_rows=1)

        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], list(STATIC_COHORT_READ_BACK_WAITS_SECONDS))

    def test_a_replace_copy_waits_for_a_replica_that_has_not_fetched_its_part(self):
        # Code 289 on a page read retries only that page instead of restarting the copy from the first person.
        u1, u2 = uuid.UUID(int=1), uuid.UUID(int=2)
        p1 = create_person(team=self.team, distinct_ids=["page-1"], uuid=u1)
        p2 = create_person(team=self.team, distinct_ids=["page-2"], uuid=u2)
        flush_persons_and_events()
        marker = timezone.now().replace(microsecond=0)
        cohort = _create_cohort(team=self.team, name="test_cohort", groups=[], is_static=True)
        Cohort.objects.filter(pk=cohort.pk).update(population_marker=marker)
        lagging = InternalCHQueryError("replica is not in quorum", code=289)

        with (
            patch("products.cohorts.backend.models.util.CH_PAGE_SIZE", 2),
            patch(
                "products.cohorts.backend.models.util.sync_execute",
                side_effect=[
                    [(str(u1), 1, 1, 100), (str(u2), 1, 1, 100)],
                    lagging,
                    [(str(u2), 1, 1, 100)],
                ],
            ) as mock_execute,
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
        ):
            insert_cohort_people_into_pg(cohort, team_id=self.team.id, min_rows=2, replace_marker=marker)

        cursors = [call.args[1]["cursor"] for call in mock_execute.call_args_list]
        self.assertEqual(cursors, ["00000000-0000-0000-0000-000000000001", str(u2), str(u2)])
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [STATIC_COHORT_READ_BACK_WAITS_SECONDS[0]])
        self.assertCountEqual(list_cohort_member_ids(self.team.id, cohort.id), [p1.id, p2.id])

    def test_copy_to_postgres_handles_member_spanning_pages_and_all_filtered_page(self):
        # Members split across a ClickHouse page boundary must be held back until the next page so their
        # rows are grouped once, and a full page where every row is filtered out must advance the cursor.
        cohort = _create_cohort(team=self.team, name="test_cohort", groups=[], is_static=True)
        # Keep deterministic ascending UUIDs so page boundaries match the ClickHouse ORDER BY person_id order.
        u1, u2, u3, u4, u5, u6 = [uuid.UUID(int=i) for i in range(1, 7)]
        persons = [
            create_person(team=self.team, distinct_ids=[f"p-{i}"], uuid=u)
            for i, u in enumerate((u1, u2, u3, u4, u5, u6), 1)
        ]
        flush_persons_and_events()
        t_old = datetime(2026, 1, 1, tzinfo=UTC)
        t_marker = datetime(2026, 2, 1, tzinfo=UTC)
        sync_execute(
            f"INSERT INTO {PERSON_STATIC_COHORT_TABLE} (id, person_id, cohort_id, team_id, _timestamp, _offset) VALUES",
            [
                # Full first page filtered out on replace (pre-floor rows for u1, u2, u3).
                (uuid.uuid4(), u1, cohort.pk, self.team.id, t_old, 0),
                (uuid.uuid4(), u2, cohort.pk, self.team.id, t_old, 0),
                (uuid.uuid4(), u3, cohort.pk, self.team.id, t_old, 0),
                # Kept row u4, then u5 split across pages 2 and 3 (first row at page 2 tail, second on page 3).
                (uuid.uuid4(), u4, cohort.pk, self.team.id, t_marker, 1),
                (uuid.uuid4(), u5, cohort.pk, self.team.id, t_marker, 1),
                (uuid.uuid4(), u5, cohort.pk, self.team.id, t_old, 0),
                (uuid.uuid4(), u6, cohort.pk, self.team.id, t_marker, 1),
            ],
        )
        Cohort.objects.filter(pk=cohort.pk).update(population_marker=t_marker)

        with patch("products.cohorts.backend.models.util.CH_PAGE_SIZE", 3):
            result = _copy_static_cohort_rows_to_pg(
                cohort, team_id=self.team.id, written_since=None, replace_marker=t_marker
            )

        self.assertEqual(result, (3, True))
        self.assertEqual(
            set(list_cohort_member_ids(team_id=self.team.id, cohort_id=cohort.pk)),
            {persons[3].id, persons[4].id, persons[5].id},
        )

    def test_copy_to_postgres_does_not_count_existing_members_as_the_rows_it_wrote(self):
        cohort = _create_cohort(team=self.team, name="test_cohort", groups=[], is_static=True)
        existing = _create_person(team_id=self.team.id, distinct_ids=["existing"], uuid=uuid.uuid4())
        added = _create_person(team_id=self.team.id, distinct_ids=["added"], uuid=uuid.uuid4())
        flush_persons_and_events()
        sync_execute(
            INSERT_PERSON_STATIC_COHORT,
            [(uuid.uuid4(), existing.uuid, cohort.pk, self.team.id, datetime(2026, 1, 1))],
        )

        with (
            patch("products.cohorts.backend.models.util.time.sleep"),
            self.assertRaises(StaticCohortReadBackIncomplete),
        ):
            insert_cohort_people_into_pg(cohort, team_id=self.team.id, min_rows=1, written_since="2026-06-01 00:00:00")

        # A retry queued before written_since existed counts every row.
        insert_cohort_people_into_pg(cohort, team_id=self.team.id, min_rows=1)
        self.assertEqual(count_cohort_members(team_id=self.team.id, cohort_id=cohort.id, consistency="strong"), 1)

        sync_execute(
            INSERT_PERSON_STATIC_COHORT,
            [(uuid.uuid4(), added.uuid, cohort.pk, self.team.id, datetime(2026, 6, 1))],
        )
        insert_cohort_people_into_pg(cohort, team_id=self.team.id, min_rows=1, written_since="2026-06-01 00:00:00")

        self.assertEqual(count_cohort_members(team_id=self.team.id, cohort_id=cohort.id, consistency="strong"), 2)

    def test_get_static_cohort_size_with_strong_consistency(self):
        cohort = _create_cohort(team=self.team, name="test_cohort", groups=[], is_static=True)

        with patch("products.cohorts.backend.models.util.count_cohort_members", return_value=42) as mock_count:
            result = get_static_cohort_size(cohort_id=cohort.id, team_id=self.team.id, consistency="strong")

        mock_count.assert_called_once_with(team_id=self.team.id, cohort_id=cohort.id, consistency="strong")
        self.assertEqual(result, 42)

    def test_get_static_cohort_size_defaults_to_eventual_consistency(self):
        cohort = _create_cohort(team=self.team, name="test_cohort", groups=[], is_static=True)

        with patch("products.cohorts.backend.models.util.count_cohort_members", return_value=10) as mock_count:
            result = get_static_cohort_size(cohort_id=cohort.id, team_id=self.team.id)

        mock_count.assert_called_once_with(team_id=self.team.id, cohort_id=cohort.id, consistency="eventual")
        self.assertEqual(result, 10)

    def test_print_cohort_hogql_query_raises_error_on_mixed_id_types_in_union(self):
        """Test that mixed ID types in UNION queries are rejected"""
        from posthog.hogql import ast

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Mixed UNION Cohort",
            query={
                "kind": "ActorsQuery",
                "source": {
                    "kind": "FunnelsActorsQuery",
                    "source": {
                        "kind": "FunnelsQuery",
                        "series": [
                            {"kind": "EventsNode", "event": "$pageview"},
                            {"kind": "EventsNode", "event": "$identify"},
                        ],
                        "interval": "day",
                        "dateRange": {"date_from": "-30d"},
                    },
                    "funnelStep": 2,
                },
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        # Mock get_query_runner to return a mock runner with our UNION query
        def mock_get_query_runner(query, team, limit_context=None):
            mock_runner = MagicMock()
            # Create a UNION with mixed ID types
            # First SELECT returns person_id, second SELECT returns distinct_id
            select1 = ast.SelectQuery(
                select=[ast.Alias(expr=ast.Field(chain=["person_id"]), alias="person_id")],
                select_from=ast.JoinExpr(table=ast.Field(chain=["persons"])),
            )
            select2 = ast.SelectQuery(
                select=[ast.Alias(expr=ast.Field(chain=["distinct_id"]), alias="distinct_id")],
                select_from=ast.JoinExpr(table=ast.Field(chain=["raw_person_distinct_ids"])),
            )
            # Properly structured SelectSetQuery with initial and subsequent queries
            mock_runner.to_query.return_value = ast.SelectSetQuery(
                initial_select_query=select1,
                subsequent_select_queries=[ast.SelectSetNode(set_operator="UNION ALL", select_query=select2)],
            )
            return mock_runner

        with patch("posthog.hogql_queries.query_runner.get_query_runner", mock_get_query_runner):
            # Should raise ValueError with clear message about mixed ID types
            with self.assertRaises(ValueError) as cm:
                print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertIn("UNION queries with mixed ID types", str(cm.exception))
        self.assertIn("not currently supported", str(cm.exception))

    def test_print_cohort_hogql_query_with_table_without_id_columns(self):
        """Test that queries without person_id, actor_id, id, or distinct_id columns raise an error"""
        from posthog.hogql import ast

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test No ID Columns Cohort",
            query={
                "kind": "ActorsQuery",
                "source": {
                    "kind": "FunnelsActorsQuery",
                    "source": {
                        "kind": "FunnelsQuery",
                        "series": [
                            {"kind": "EventsNode", "event": "$pageview"},
                            {"kind": "EventsNode", "event": "$identify"},
                        ],
                        "interval": "day",
                        "dateRange": {"date_from": "-30d"},
                    },
                    "funnelStep": 2,
                },
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        # Mock get_query_runner to return a query with no recognizable ID columns
        def mock_get_query_runner(query, team, limit_context=None):
            mock_runner = MagicMock()
            # SELECT with only non-ID columns
            select_query = ast.SelectQuery(
                select=[ast.Alias(expr=ast.Field(chain=["some_column"]), alias="some_column")],
                select_from=ast.JoinExpr(table=ast.Field(chain=["some_table"])),
            )
            mock_runner.to_query.return_value = select_query
            return mock_runner

        with patch("posthog.hogql_queries.query_runner.get_query_runner", mock_get_query_runner):
            # Should raise ValueError about missing ID columns
            with self.assertRaises(ValueError) as cm:
                print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertIn("Could not find a person_id, actor_id, id, or distinct_id column", str(cm.exception))

    def test_print_cohort_hogql_query_with_distinct_id_column(self):
        """Test that queries with explicit distinct_id column are wrapped with person_distinct_id2 lookup"""
        from posthog.hogql import ast

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Distinct ID Column Cohort",
            query={
                "kind": "ActorsQuery",
                "source": {
                    "kind": "FunnelsActorsQuery",
                    "source": {
                        "kind": "FunnelsQuery",
                        "series": [
                            {"kind": "EventsNode", "event": "$pageview"},
                            {"kind": "EventsNode", "event": "$identify"},
                        ],
                        "interval": "day",
                        "dateRange": {"date_from": "-30d"},
                    },
                    "funnelStep": 2,
                },
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        # Mock get_query_runner to return a query with explicit distinct_id column
        def mock_get_query_runner(query, team, limit_context=None):
            mock_runner = MagicMock()
            # Query with explicit distinct_id column (not SELECT *)
            select_query = ast.SelectQuery(
                select=[ast.Alias(expr=ast.Field(chain=["distinct_id"]), alias="distinct_id")],
                select_from=ast.JoinExpr(table=ast.Field(chain=["raw_person_distinct_ids"])),
            )
            mock_runner.to_query.return_value = select_query
            return mock_runner

        with patch("posthog.hogql_queries.query_runner.get_query_runner", mock_get_query_runner):
            result = print_cohort_hogql_query(cohort, context, team=self.team)

        # Should wrap with person_distinct_id2 lookup
        self.assertIn("person_distinct_id2", result)
        self.assertIn("argMax(person_id, version) as actor_id", result)
        self.assertIn("WHERE distinct_id IN", result)
        # Should include settings
        self.assertIn("SETTINGS", result)
        if not CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA:
            self.assertNotIn("json_type_escape_dots_in_keys", result)

        with (
            override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", str(self.team.id)),
            patch("posthog.hogql_queries.query_runner.get_query_runner", mock_get_query_runner),
        ):
            switched = print_cohort_hogql_query(
                cohort, HogQLContext(team_id=self.team.id, enable_select_queries=True), team=self.team
            )
        self.assertIn("json_type_escape_dots_in_keys=1", switched)
        self.assertIn("output_format_json_escape_forward_slashes=0", switched)

    def test_recalculate_cohortpeople_hogql_sends_the_native_read_settings_for_a_switched_team(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="switched",
            groups=[{"properties": [{"key": "$browser", "value": "Chrome", "type": "person"}]}],
        )
        history = CohortCalculationHistory.objects.create(
            team=self.team, cohort=cohort, filters={}, started_at=timezone.now()
        )

        with (
            override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", str(self.team.id)),
            patch("products.cohorts.backend.models.util.sync_execute", return_value=0) as execute,
        ):
            _recalculate_cohortpeople_for_team_hogql(cohort, 1, self.team, history)
        settings = execute.call_args.kwargs["settings"]
        self.assertEqual(settings["json_type_escape_dots_in_keys"], 1)
        self.assertEqual(settings["output_format_json_escape_forward_slashes"], 0)

    def _assert_flag_call_memory_capped(self, settings: dict[str, Any]) -> None:
        cap = FLAG_CALLS_UNKEYED_FEATURE_READ_MAX_MEMORY_BYTES
        self.assertEqual(settings["max_memory_usage"], cap)
        self.assertEqual(settings["max_bytes_before_external_group_by"], cap // 2)
        self.assertEqual(settings["max_bytes_before_external_sort"], cap // 2)

    def _recalculate_cohort_that_reads_a_feature_property_on_mode_2(self) -> Any:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY},
        )
        cohort = Cohort.objects.create(
            team=self.team,
            name="saw new-checkout",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {
                                    "key": "$feature_flag_called",
                                    "type": "behavioral",
                                    "value": "performed_event",
                                    "event_type": "events",
                                    "time_value": 30,
                                    "time_interval": "day",
                                    "event_filters": [
                                        {
                                            "key": "$feature/new-checkout",
                                            "type": "event",
                                            "value": "true",
                                            "operator": "exact",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                }
            },
        )
        history = CohortCalculationHistory.objects.create(
            team=self.team, cohort=cohort, filters={}, started_at=timezone.now()
        )

        with (
            patch("products.feature_flags.backend.facade.flags.is_flag_evaluations_table_enabled", return_value=True),
            patch("products.cohorts.backend.models.util.sync_execute", return_value=0) as execute,
        ):
            _recalculate_cohortpeople_for_team_hogql(cohort, 1, self.team, history)
        return execute.call_args

    def test_recalculation_caps_memory_for_a_cohort_that_reads_a_feature_property_on_mode_2(self):
        call = self._recalculate_cohort_that_reads_a_feature_property_on_mode_2()

        self._assert_flag_call_memory_capped(call.kwargs["settings"])

    def test_recalculation_reads_a_boolean_feature_property_from_its_flag_subcolumn_on_mode_2(self):
        PropertyDefinition.objects.create(
            team=self.team, name="$feature/new-checkout", property_type="Boolean", type=PropertyDefinition.Type.EVENT
        )
        # Cloud teams default to the optimized property-groups mode, which reads flag_evaluations from its maps.
        with patch("posthog.hogql.modifiers.is_cloud", return_value=True):
            sql = self._recalculate_cohort_that_reads_a_feature_property_on_mode_2().args[0]

        assert "properties_group_feature_flags.`key_$feature/new-checkout`" in sql, sql
        assert "properties_group_feature_flags[" not in sql, sql
        assert re.search(r"has\([\w.]*properties_group_feature_flags", sql) is None, sql

    @parameterized.expand(
        [
            ("append", None),
            ("replace", datetime(2026, 11, 7, 12, 0, tzinfo=UTC)),
        ]
    )
    def test_insert_actors_into_cohort_by_query_caps_memory_when_the_context_marks_a_flag_call_read(
        self, _name: str, replace_marker: datetime | None
    ):
        from products.cohorts.backend.models.util import insert_actors_into_cohort_by_query

        cohort = Cohort.objects.create(team=self.team, name="Static Query Cohort", is_static=True)
        context = HogQLContext(team_id=self.team.id, enable_select_queries=True, cap_flag_call_memory=True)

        with patch("products.cohorts.backend.models.util.sync_execute") as execute:
            insert_actors_into_cohort_by_query(
                cohort, "SELECT 1", {}, context, team_id=self.team.id, replace_marker=replace_marker
            )
        self._assert_flag_call_memory_capped(execute.call_args.kwargs["settings"])

    def test_print_cohort_hogql_query_with_select_star_raises_error(self):
        """Test that SELECT * queries without explicit ID columns raise an error"""
        from posthog.hogql import ast

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test SELECT * Cohort",
            query={
                "kind": "ActorsQuery",
                "source": {
                    "kind": "FunnelsActorsQuery",
                    "source": {
                        "kind": "FunnelsQuery",
                        "series": [
                            {"kind": "EventsNode", "event": "$pageview"},
                            {"kind": "EventsNode", "event": "$identify"},
                        ],
                        "interval": "day",
                        "dateRange": {"date_from": "-30d"},
                    },
                    "funnelStep": 2,
                },
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        # Mock get_query_runner to return a query with SELECT * from a table without known ID handling
        def mock_get_query_runner(query, team, limit_context=None):
            mock_runner = MagicMock()
            # SELECT * from a table that's not events or persons should raise an error
            select_query = ast.SelectQuery(
                select=[ast.Field(chain=["*"])],
                select_from=ast.JoinExpr(table=ast.Field(chain=["some_other_table"])),
            )
            mock_runner.to_query.return_value = select_query
            return mock_runner

        with patch("posthog.hogql_queries.query_runner.get_query_runner", mock_get_query_runner):
            # Should raise ValueError about missing ID columns
            with self.assertRaises(ValueError) as cm:
                print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertIn("Could not find a person_id, actor_id, id, or distinct_id column", str(cm.exception))

    def test_print_cohort_hogql_query_drops_order_by_on_stripped_alias(self):
        """An ActorsQuery ordering by a computed select alias must not dangle once we collapse the SELECT.

        Without clearing ORDER BY, the alias is stripped from the SELECT but still referenced by the
        ORDER BY, so HogQL resolution raises `QueryError: Unable to resolve field: <alias>`.
        """
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Ordered Actors Cohort",
            query={
                "kind": "ActorsQuery",
                "select": ["actor_id", "count() as event_count"],
                "orderBy": ["event_count DESC"],
                "source": {
                    "kind": "InsightActorsQuery",
                    "source": {
                        "kind": "TrendsQuery",
                        "series": [{"kind": "EventsNode", "event": "$pageview"}],
                        # Total-value aggregation so the actors query targets all matched people
                        # rather than a single interval (which would require a `day`).
                        "trendsFilter": {"display": "BoldNumber"},
                    },
                },
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        # Before the fix this raised `QueryError: Unable to resolve field: event_count`.
        # Producing SQL at all is the core regression check; the top-level ORDER BY must be gone
        # and the SELECT collapsed to the actor column. (`event_count` may still appear as a
        # harmless unused column in an inner subquery, which the collapse does not descend into.)
        sql = print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertNotIn("order by", sql.lower())
        self.assertIn("as actor_id", sql.lower())

    def test_print_cohort_hogql_query_keeps_order_by_and_limit_for_bounded_query(self):
        """A bounded cohort query (ORDER BY + LIMIT on a real column) must stay deterministic.

        Here the ORDER BY targets a real column that survives the SELECT collapse, so dropping it
        would leave the LIMIT selecting an arbitrary, non-deterministic subset on every recalculation.
        Both the ordering and the limit must be preserved.
        """
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Bounded Actors Cohort",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT id AS actor_id, created_at FROM persons ORDER BY created_at DESC LIMIT 100",
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        sql = print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertIn("order by", sql.lower())
        self.assertIn("limit 100", sql.lower())
        self.assertIn("as actor_id", sql.lower())

    @parameterized.expand(
        [
            ("events_source", "SELECT count() AS cnt FROM events", "actor_id"),
            ("persons_source", "SELECT properties.email AS email FROM persons", "actor_id"),
        ]
    )
    def test_print_cohort_hogql_query_source_without_id_column_uses_table_fallback(self, _name, source_sql, expected):
        # A stored ActorsQuery whose source selects no id-named column used to crash in
        # ActorsQueryRunner.to_query with "Source query must have an id column" before
        # print_cohort_hogql_query could apply its events→person.id / persons→id fallback.
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Source Without ID Column",
            query={
                "kind": "ActorsQuery",
                "source": {"kind": "HogQLQuery", "query": source_sql},
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        sql = print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertIn(expected, sql)

    def test_print_cohort_hogql_query_source_without_id_column_still_raises_when_unresolvable(self):
        # When the source has no id column and its table isn't events/persons, the fallback
        # can't resolve an actor id — surface the clear "Could not find" error, not a crash
        # deep inside to_query.
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Unresolvable Source",
            query={
                "kind": "ActorsQuery",
                "source": {"kind": "HogQLQuery", "query": "SELECT count() AS cnt FROM sessions"},
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        with self.assertRaises(ValueError) as cm:
            print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertIn("Could not find a person_id, actor_id, id, or distinct_id column", str(cm.exception))

    @parameterized.expand(
        [
            # Unbounded query: positional GROUP BY must be inlined (bounded ORDER BY is exercised below).
            (
                "unbounded_group_by",
                "SELECT count(), person_id FROM events GROUP BY 2",
                "group by 2",
                "group by",
            ),
            # Bounded query keeps its ORDER BY, so a positional ORDER BY must be inlined too.
            (
                "bounded_order_by",
                "SELECT person_id, count() AS cnt FROM events GROUP BY 1 ORDER BY 2 DESC LIMIT 100",
                "order by 2",
                "order by count()",
            ),
            # LIMIT BY is also positional and marks the query bounded, so its ordinal must be inlined too.
            (
                "bounded_limit_by",
                "SELECT person_id, event FROM events ORDER BY person_id LIMIT 1 BY 2",
                "by 2",
                "by events.event",
            ),
        ]
    )
    def test_print_cohort_hogql_query_resolves_positional_references(
        self, _name, query, dangling_ordinal, resolved_clause
    ):
        # A positional GROUP BY/ORDER BY ordinal (e.g. `GROUP BY 2`) references the Nth SELECT
        # expression. Collapsing the SELECT to the single actor column leaves any ordinal past the
        # first pointing out of bounds, so ClickHouse rejects the query and the cohort never fills.
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Positional Cohort",
            query={"kind": "HogQLQuery", "query": query},
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        sql = print_cohort_hogql_query(cohort, context, team=self.team).lower()

        self.assertIn("as actor_id", sql)
        # The ordinal must be inlined to the real expression, not left dangling past the collapsed SELECT.
        self.assertNotIn(dangling_ordinal, sql)
        # Dropping the clause outright would also remove the ordinal, but it would change who lands in
        # the cohort, so the clause itself has to survive.
        self.assertIn(resolved_clause, sql)

    def test_print_cohort_hogql_query_leaves_positional_references_on_wildcard_select(self):
        # `*` is a single node in the SELECT list until the resolver fans it out into one node per
        # column, and ClickHouse numbers positional arguments against that expanded list. Guessing
        # which expression ordinal 2 means here would quietly build a different cohort, so the
        # ordinals stay untouched and the query keeps failing the way it does without any inlining.
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Wildcard Positional Cohort",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT *, count() AS cnt FROM events GROUP BY 1 ORDER BY 2 DESC LIMIT 100",
            },
        )

        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        sql = print_cohort_hogql_query(cohort, context, team=self.team).lower()

        self.assertIn("group by 1", sql)
        self.assertIn("order by 2", sql)

    @parameterized.expand(
        [
            ("append", None, {}),
            # A replace prunes on what it reads back, so its insert must be a quorum write.
            (
                "replace",
                datetime(2026, 11, 7, 12, 0, tzinfo=UTC),
                {**REPLACE_INSERT_QUORUM_SETTINGS, "insert_distributed_sync": 1},
            ),
        ]
    )
    def test_insert_actors_into_cohort_by_query_uses_offline_workload_and_cohort_timeout_settings(
        self, _name: str, replace_marker: datetime | None, mode_settings: dict[str, Any]
    ):
        from posthog.clickhouse.client.connection import ClickHouseUser, Workload

        from products.cohorts.backend.models.util import (
            COHORT_QUERY_TIMEOUT_SECONDS,
            insert_actors_into_cohort_by_query,
        )

        cohort = Cohort.objects.create(team=self.team, name="Static Query Cohort", is_static=True)
        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        with patch("products.cohorts.backend.models.util.sync_execute") as mock_sync_execute:
            insert_actors_into_cohort_by_query(
                cohort,
                "SELECT id AS actor_id FROM persons",
                {"custom_param": "val"},
                context,
                team_id=self.team.id,
                replace_marker=replace_marker,
            )

        mock_sync_execute.assert_called_once()
        _, kwargs = mock_sync_execute.call_args
        self.assertEqual(
            kwargs["settings"],
            {
                "max_execution_time": COHORT_QUERY_TIMEOUT_SECONDS,
                "send_timeout": COHORT_QUERY_TIMEOUT_SECONDS,
                "receive_timeout": COHORT_QUERY_TIMEOUT_SECONDS,
                "max_bytes_before_external_group_by": 21 * 1024**3,
                "max_bytes_before_external_sort": 21 * 1024**3,
                "max_bytes_ratio_before_external_group_by": 0,
                "max_bytes_ratio_before_external_sort": 0,
                **events_read_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA),
                **mode_settings,
            },
        )
        self.assertEqual(kwargs["workload"], Workload.OFFLINE)
        self.assertEqual(kwargs["ch_user"], ClickHouseUser.COHORTS)
        self.assertEqual(kwargs["team_id"], self.team.id)

    def _static_cohort_stamps(self, cohort: Cohort) -> dict[str, tuple[int, datetime]]:
        rows = sync_execute(
            f"SELECT person_id, count(), max(_timestamp) FROM {PERSON_STATIC_COHORT_TABLE} "
            "WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s GROUP BY person_id",
            {"team_id": self.team.pk, "cohort_id": cohort.pk},
        )
        return {str(person_id): (count, _timestamp.replace(tzinfo=UTC)) for person_id, count, _timestamp in rows}

    def test_replace_restamps_every_match_then_prunes_both_stores(self):
        # Random uuids: this class shares one team across tests and never clears ClickHouse, so a
        # fixed uuid can collide with a person an earlier test wrote.
        kept, new, stale, pg_only = (
            create_person(team=self.team, distinct_ids=[name], properties={"tag": tag}, uuid=uuid4())
            for name, tag in (("kept", "in"), ("new", "in"), ("stale", "out"), ("pg_only", "out"))
        )
        other_person = create_person(team=self.team, distinct_ids=["other"], uuid=uuid4())
        flush_persons_and_events()
        cohort = Cohort.objects.create(
            team=self.team,
            name="replace",
            is_static=True,
            query={"kind": "HogQLQuery", "query": "SELECT id FROM persons WHERE properties.tag = 'in'"},
            pending_population_mode=CohortPopulationMode.REPLACE,
        )
        cohort.insert_users_list_by_uuid([str(kept.uuid), str(stale.uuid)], team_id=self.team.pk)
        # A member whose person can't be resolved, as a person not yet on a replica would be.
        unresolved_id = 987_654_321
        insert_cohort_members(self.team.pk, cohort.pk, [unresolved_id, pg_only.id], None)

        other_cohort = Cohort.objects.create(team=self.team, name="other", is_static=True)
        other_cohort.insert_users_list_by_uuid([str(other_person.uuid)], team_id=self.team.pk)

        with time_machine.travel(timezone.now() + timedelta(seconds=10), tick=False):
            marker = mint_population_marker(cohort, team_id=self.team.pk)
            assert marker is not None
            written = insert_cohort_query_actors_into_ch(cohort, team=self.team, replace_marker=marker)
            insert_cohort_people_into_pg(cohort, team_id=self.team.pk, replace_marker=marker, min_rows=written)
            before_prune = self._static_cohort_stamps(cohort)
            # One member per page, so the cursor has to move past deleted members. One id per person lookup,
            # so a batch spans several lookups, each within the replica's cap.
            with (
                patch("products.cohorts.backend.models.util.PRUNE_PAGE_SIZE", 1),
                patch("posthog.models.person.util.PERSONHOG_BATCH_SIZE", 1),
                patch(
                    "products.cohorts.backend.models.util.delete_cohort_members_by_person_ids",
                    wraps=delete_cohort_members_by_person_ids,
                ) as delete_calls,
            ):
                removed = prune_members_absent_from_replace(cohort, team_id=self.team.pk, marker=marker, floor=marker)
            prune_stale_static_cohort_rows(cohort.pk, team_id=self.team.pk, marker=marker, floor=marker)

        # Both stale members are checked in one batch and removed in one delete call, never one per member,
        # though they were listed on separate pages. And a delete chunk must stay within what that call accepts.
        self.assertEqual(delete_calls.call_count, 1)
        self.assertEqual(set(delete_calls.call_args.args[2]), {stale.id, pg_only.id})
        self.assertLessEqual(PRUNE_DELETE_CHUNK, DELETE_COHORT_MEMBERS_BY_PERSON_IDS_MAX)

        # The existing member who still matches gets a second row at the marker. The append insert
        # would skip them, and the prune would then delete a member the query still matches.
        self.assertEqual(
            (written, before_prune[str(kept.uuid)], before_prune[str(new.uuid)][1]),
            (2, (2, marker), marker),
        )
        self.assertEqual(removed, 2)
        self.assertEqual(set(list_cohort_member_ids(self.team.pk, cohort.pk)), {kept.id, new.id, unresolved_id})
        self.assertEqual(self._static_cohort_stamps(cohort), {str(kept.uuid): (1, marker), str(new.uuid): (1, marker)})
        self.assertEqual(list_cohort_member_ids(self.team.pk, other_cohort.pk), [other_person.id])
        self.assertEqual(len(self._static_cohort_stamps(other_cohort)), 1)

    def test_replace_prune_restores_a_member_whose_row_arrives_late(self):
        late = create_person(team=self.team, distinct_ids=["late"], uuid=uuid4())
        # A stale member whose row never arrives, so the re-check must restore only the late one.
        gone = create_person(team=self.team, distinct_ids=["gone"], uuid=uuid4())
        cohort = Cohort.objects.create(team=self.team, name="replace", is_static=True)
        insert_cohort_members(self.team.pk, cohort.pk, [late.id, gone.id], None)
        marker = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        Cohort.objects.filter(pk=cohort.pk).update(population_marker=marker)

        # An add that read the cohort's mode before the replace claim landed lagged on the replica the prune read, then replicated before the re-check.
        events: list[str] = []
        presence = iter([set(), {str(late.uuid)}])

        def check_presence(*args: Any, **_kwargs: Any) -> set[str]:
            events.append("check")
            return next(presence)

        def delete(*args: Any) -> int:
            events.append("delete")
            return delete_cohort_members_by_person_ids(*args)

        with (
            patch("products.cohorts.backend.models.util.REPLACE_PRUNE_SETTLE_SECONDS", 1),
            patch("products.cohorts.backend.models.util.time.sleep", side_effect=lambda _: events.append("wait")),
            patch("products.cohorts.backend.models.util._uuids_with_kept_rows", side_effect=check_presence),
            patch("products.cohorts.backend.models.util.delete_cohort_members_by_person_ids", side_effect=delete),
        ):
            removed = prune_members_absent_from_replace(cohort, team_id=self.team.pk, marker=marker, floor=marker)

        # The re-check has to come after the delete and the wait, or it can't see a row that arrived late.
        self.assertEqual(events, ["check", "delete", "wait", "check"])
        self.assertEqual((removed, list_cohort_member_ids(self.team.pk, cohort.pk)), (1, [late.id]))

    def test_replace_prune_re_checks_within_the_loop_once_a_settle_batch_fills(self):
        first, second = (create_person(team=self.team, distinct_ids=[name], uuid=uuid4()) for name in ("one", "two"))
        cohort = Cohort.objects.create(team=self.team, name="replace", is_static=True)
        insert_cohort_members(self.team.pk, cohort.pk, [first.id, second.id], None)
        marker = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        Cohort.objects.filter(pk=cohort.pk).update(population_marker=marker)
        events: list[str] = []

        def delete(*args: Any) -> int:
            events.append("delete")
            return delete_cohort_members_by_person_ids(*args)

        def check_presence(*args: Any, **_kwargs: Any) -> set[str]:
            events.append("check")
            return set()

        # One member per delete chunk and a settle batch of one, so the re-check runs inside the loop after each
        # chunk, not only once at the end.
        with (
            patch("products.cohorts.backend.models.util.PRUNE_DELETE_CHUNK", 1),
            patch("products.cohorts.backend.models.util.REPLACE_PRUNE_SETTLE_BATCH", 1),
            patch("products.cohorts.backend.models.util.REPLACE_PRUNE_SETTLE_SECONDS", 1),
            patch("products.cohorts.backend.models.util.time.sleep", side_effect=lambda _: events.append("wait")),
            patch("products.cohorts.backend.models.util._uuids_with_kept_rows", side_effect=check_presence),
            patch("products.cohorts.backend.models.util.delete_cohort_members_by_person_ids", side_effect=delete),
        ):
            removed = prune_members_absent_from_replace(cohort, team_id=self.team.pk, marker=marker, floor=marker)

        self.assertEqual(events, ["check", "delete", "wait", "check", "delete", "wait", "check"])
        self.assertEqual((removed, list_cohort_member_ids(self.team.pk, cohort.pk)), (2, []))

    def test_replace_prune_handles_multiple_check_batches(self):
        stale1, stale2, kept = (
            create_person(team=self.team, distinct_ids=[name], uuid=uuid4()) for name in ("s1", "s2", "k1")
        )
        cohort = Cohort.objects.create(team=self.team, name="multi-batch prune", is_static=True)
        insert_cohort_members(self.team.pk, cohort.pk, [stale1.id, stale2.id, kept.id], None)
        marker = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        Cohort.objects.filter(pk=cohort.pk).update(population_marker=marker)
        sync_execute(
            f"INSERT INTO {PERSON_STATIC_COHORT_TABLE} (id, person_id, cohort_id, team_id, _timestamp, _offset) VALUES",
            [(uuid4(), kept.uuid, cohort.pk, self.team.pk, marker, REPLACE_ROW_OFFSET)],
        )

        # Patch both PRUNE_PAGE_SIZE and REPLACE_PRUNE_CHECK_BATCH to 1 so _member_id_batches yields inside the loop
        # (not only the trailing batch) and runs separate presence checks across batches.
        with (
            patch("products.cohorts.backend.models.util.PRUNE_PAGE_SIZE", 1),
            patch("products.cohorts.backend.models.util.REPLACE_PRUNE_CHECK_BATCH", 1),
            patch(
                "products.cohorts.backend.models.util._uuids_with_kept_rows", wraps=_uuids_with_kept_rows
            ) as mock_kept,
        ):
            removed = prune_members_absent_from_replace(cohort, team_id=self.team.pk, marker=marker, floor=marker)

        self.assertEqual(removed, 2)
        self.assertEqual(list_cohort_member_ids(self.team.pk, cohort.pk), [kept.id])
        self.assertGreaterEqual(mock_kept.call_count, 3)

    def test_replace_presence_check_reads_with_sequential_consistency(self):
        # One ClickHouse node behaves the same without the setting, but a lagging replica wouldn't: the prune would
        # then delete members the query still matches.
        marker = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        with patch("products.cohorts.backend.models.util.sync_execute", return_value=[]) as mock_sync_execute:
            _uuids_with_kept_rows(1, self.team.pk, [str(uuid4())], marker, floor=marker)

        self.assertEqual(mock_sync_execute.call_args.kwargs["settings"], REPLACE_READ_SETTINGS)

    def test_uuids_with_kept_rows_waits_for_a_replica_not_in_quorum(self):
        marker = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        person_id = uuid4()
        lagging = InternalCHQueryError("replica is not in quorum", code=289)

        with (
            patch(
                "products.cohorts.backend.models.util.sync_execute", side_effect=[lagging, [(person_id,)]]
            ) as mock_exec,
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
        ):
            present = _uuids_with_kept_rows(1, self.team.pk, [str(person_id)], marker, floor=marker)

        self.assertEqual(present, {str(person_id)})
        self.assertEqual(mock_exec.call_count, 2)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [STATIC_COHORT_READ_BACK_WAITS_SECONDS[0]])

    def test_mint_population_marker_loses_to_a_newer_attempt(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="replace",
            is_static=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
        )
        newer = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        Cohort.objects.filter(pk=cohort.pk).update(population_marker=newer)

        # The in-memory cohort still holds the marker this attempt read, which is no longer stored.
        self.assertIsNone(mint_population_marker(cohort, team_id=self.team.pk))
        self.assertEqual(Cohort.objects.get(pk=cohort.pk).population_marker, newer)

    def test_mint_population_marker_refuses_rows_stamped_ahead_of_the_clock(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="replace",
            is_static=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
        )
        sync_execute(
            f"INSERT INTO {PERSON_STATIC_COHORT_TABLE} (id, person_id, cohort_id, team_id, _timestamp, _offset) VALUES",
            [
                {
                    "id": str(uuid4()),
                    "person_id": str(uuid4()),
                    "cohort_id": cohort.pk,
                    "team_id": self.team.pk,
                    "_timestamp": timezone.now() + timedelta(hours=1),
                    "_offset": 0,
                }
            ],
        )

        with self.assertRaises(PopulationMarkerClockSkew):
            mint_population_marker(cohort, team_id=self.team.pk)
        self.assertIsNone(Cohort.objects.get(pk=cohort.pk).population_marker)

    def test_mint_population_marker_refuses_cohort_whose_mode_is_no_longer_replace(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="replace",
            is_static=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
        )
        Cohort.objects.filter(pk=cohort.pk).update(pending_population_mode=None)

        self.assertIsNone(mint_population_marker(cohort, team_id=self.team.pk))
        self.assertIsNone(Cohort.objects.get(pk=cohort.pk).population_marker)

    def test_mint_population_marker_waits_for_a_second_after_the_newest_row(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="replace",
            is_static=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
        )
        now = datetime(2026, 11, 7, 12, 0, 0, 400_000, tzinfo=UTC)
        row_second = now.replace(microsecond=0)

        with (
            time_machine.travel(now, tick=False) as clock,
            patch("products.cohorts.backend.models.util.time.sleep", side_effect=clock.shift) as mock_sleep,
        ):
            # A row stamped in the current second: a marker in that same second wouldn't sort after it.
            insert_static_cohort([uuid4()], cohort.pk, team_id=self.team.pk)
            marker = mint_population_marker(cohort, team_id=self.team.pk)

        mock_sleep.assert_called_once_with(1.0)
        self.assertEqual(marker, row_second + timedelta(seconds=1))

    def test_mint_population_marker_waits_for_a_replica_not_in_quorum(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="replace",
            is_static=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
        )
        now = datetime(2026, 11, 7, 12, 0, 10, tzinfo=UTC)
        lagging = InternalCHQueryError("replica is not in quorum", code=289)

        with (
            time_machine.travel(now, tick=False),
            patch("products.cohorts.backend.models.util.sync_execute", side_effect=[lagging, [(None,)]]) as mock_exec,
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
        ):
            marker = mint_population_marker(cohort, team_id=self.team.pk)

        self.assertEqual(marker, now)
        self.assertEqual(mock_exec.call_count, 2)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [STATIC_COHORT_READ_BACK_WAITS_SECONDS[0]])

    @parameterized.expand(
        [
            ("stored_marker", "population_marker"),
            # A sweep reset cleared the stored marker of an attempt that minted on a faster clock and wrote no rows.
            ("first_marker_after_sweep_reset", "population_first_marker"),
        ]
    )
    def test_mint_population_marker_waits_past_marker_ahead_of_clickhouse_rows(self, _name: str, field: str):
        now = datetime(2026, 11, 7, 12, 0, 10, tzinfo=UTC)
        ahead = now + timedelta(seconds=2)
        cohort = Cohort.objects.create(
            team=self.team,
            name="replace",
            is_static=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
            **{field: ahead},
        )

        with (
            time_machine.travel(now, tick=False) as clock,
            patch("products.cohorts.backend.models.util.time.sleep", side_effect=clock.shift) as mock_sleep,
        ):
            marker = mint_population_marker(cohort, team_id=self.team.pk)

        mock_sleep.assert_called_once_with(3.0)
        self.assertEqual(marker, ahead + timedelta(seconds=1))
        # The run's first marker is kept once set, and the instance matches the row.
        expected_first_marker = ahead if field == "population_first_marker" else marker
        self.assertEqual(cohort.population_first_marker, expected_first_marker)
        self.assertEqual(Cohort.objects.get(pk=cohort.pk).population_first_marker, expected_first_marker)

    def test_a_superseded_replace_copies_and_prunes_nothing(self):
        member = create_person(team=self.team, distinct_ids=["member"], uuid=uuid4())
        flush_persons_and_events()
        cohort = Cohort.objects.create(
            team=self.team, name="replace", is_static=True, pending_population_mode=CohortPopulationMode.REPLACE
        )
        old_marker = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        # A newer attempt stored its own marker after this one minted its marker and wrote its rows.
        Cohort.objects.filter(pk=cohort.pk).update(population_marker=old_marker + timedelta(seconds=30))
        sync_execute(
            f"INSERT INTO {PERSON_STATIC_COHORT_TABLE} (id, person_id, cohort_id, team_id, _timestamp, _offset) VALUES",
            [
                {
                    "id": str(uuid4()),
                    "person_id": str(member.uuid),
                    "cohort_id": cohort.pk,
                    "team_id": self.team.pk,
                    "_timestamp": old_marker,
                    "_offset": 0,
                }
            ],
        )

        with self.assertRaises(PopulationSuperseded):
            insert_cohort_people_into_pg(cohort, team_id=self.team.pk, replace_marker=old_marker, min_rows=1)
        self.assertEqual(list_cohort_member_ids(self.team.pk, cohort.pk), [])

        # The prune stops before its first delete too, though the member has no row at its marker.
        stale = create_person(team=self.team, distinct_ids=["stale"], uuid=uuid4())
        insert_cohort_members(self.team.pk, cohort.pk, [stale.id], None)
        later_marker = old_marker + timedelta(seconds=10)
        with (
            patch("products.cohorts.backend.models.util.delete_cohort_members_by_person_ids") as mock_delete,
            self.assertRaises(PopulationSuperseded),
        ):
            prune_members_absent_from_replace(cohort, team_id=self.team.pk, marker=later_marker, floor=later_marker)
        mock_delete.assert_not_called()
        self.assertEqual(list_cohort_member_ids(self.team.pk, cohort.pk), [stale.id])

    def test_insert_cohort_filter_actors_into_ch_sends_the_native_read_settings_for_a_switched_team(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="switched static",
            is_static=True,
            groups=[{"properties": [{"key": "$browser", "value": "Chrome", "type": "person"}]}],
        )

        with (
            override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", str(self.team.id)),
            patch("products.cohorts.backend.models.util.sync_execute") as execute,
        ):
            insert_cohort_filter_actors_into_ch(cohort, team=self.team)
        settings = execute.call_args.kwargs["settings"]
        self.assertEqual(settings["json_type_escape_dots_in_keys"], 1)
        self.assertEqual(settings["output_format_json_escape_forward_slashes"], 0)

    @parameterized.expand(
        [
            (
                "multi_column_with_having_on_select_alias",
                "SELECT person_id, count() AS msd, any(event) AS domain FROM events GROUP BY person_id HAVING msd >= 2",
            ),
            (
                "multi_column_with_where_on_select_alias",
                "SELECT id AS person_id, properties.email AS msd, properties.domain AS domain FROM persons WHERE domain IS NOT NULL",
            ),
            (
                "multi_column_with_bounded_order_by_on_select_alias",
                "SELECT id AS person_id, toStartOfDay(created_at) AS msd, properties.domain AS domain FROM persons ORDER BY msd DESC LIMIT 50",
            ),
            (
                "single_column_non_field_aliased_as_person_id",
                "SELECT toUUID(person_id) AS person_id FROM events",
            ),
            (
                "grouped_by_non_actor_column_with_aggregated_id",
                "SELECT properties.email AS email, any(id) AS id FROM persons GROUP BY properties.email",
            ),
            (
                "group_by_all_with_extra_columns",
                "SELECT person_id, event AS domain, count() AS msd FROM events GROUP BY ALL",
            ),
            (
                "events_person_dot_id_with_extra_columns",
                "SELECT person.id, count() AS msd FROM events GROUP BY person.id HAVING msd >= 1",
            ),
            (
                "joined_persons_repeated_qualified_id",
                "SELECT p.id, q.id FROM persons AS p JOIN persons AS q ON p.id = q.id",
            ),
            (
                "joined_persons_qualified_id_with_id_alias_sibling",
                "SELECT p.id AS id, q.id FROM persons AS p JOIN persons AS q ON p.id = q.id",
            ),
            (
                "joined_persons_sibling_named_like_generated_alias",
                "SELECT p.id, p.created_at AS __cohort_id FROM persons AS p",
            ),
            (
                "union_of_grouped_and_plain_distinct_id_branches",
                "SELECT distinct_id FROM events GROUP BY distinct_id UNION ALL SELECT distinct_id FROM events",
            ),
            (
                "events_distinct_id_aggregating_with_having",
                "SELECT distinct_id, count() AS n FROM events GROUP BY distinct_id HAVING n >= 3",
            ),
        ]
    )
    def test_print_cohort_hogql_query_supports_multi_column_aliased_and_aggregating_queries(
        self, _name: str, hogql_query: str
    ):
        # Person rows outlive each test in ClickHouse, so a fixed uuid could pick up another test's properties.
        p_with_domain = _create_person(
            team_id=self.team.pk,
            distinct_ids=[f"p_domain_{_name}"],
            properties={"email": f"with_{_name}@example.com", "domain": "example.com"},
            uuid=uuid.uuid4(),
        )
        p_without_domain = _create_person(
            team_id=self.team.pk,
            distinct_ids=[f"p_nodomain_{_name}"],
            properties={"email": f"without_{_name}@example.com"},
            uuid=uuid.uuid4(),
        )
        flush_persons_and_events()

        cohort = Cohort.objects.create(
            team=self.team,
            name=f"Test Cohort {_name}",
            is_static=True,
            query={"kind": "HogQLQuery", "query": hogql_query},
        )
        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        sql = print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertIn("as actor_id", sql.lower())
        self.assertIn("max_execution_time=1200", sql)
        self.assertNotIn("max_bytes_before_external_group_by", sql)
        insert_cohort_query_actors_into_ch(cohort, team=self.team)

        if _name == "multi_column_with_where_on_select_alias":
            rows = sync_execute(
                f"SELECT person_id FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
                {"team_id": self.team.id, "cohort_id": cohort.id},
            )
            member_ids = {str(r[0]) for r in rows}
            self.assertIn(str(p_with_domain.uuid), member_ids)
            self.assertNotIn(str(p_without_domain.uuid), member_ids)

    def test_print_cohort_hogql_query_with_multi_column_distinct_id_query(self):
        from posthog.hogql import ast
        from posthog.hogql.parser import parse_select

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Multi-Column Distinct ID Cohort",
            is_static=True,
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
        )
        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        def mock_get_query_runner(query, team, limit_context=None):
            mock_runner = MagicMock()
            mock_runner.to_query.return_value = cast(
                ast.SelectQuery,
                parse_select(
                    "SELECT distinct_id, count() AS msd FROM raw_person_distinct_ids GROUP BY distinct_id HAVING msd >= 1"
                ),
            )
            return mock_runner

        with patch("posthog.hogql_queries.query_runner.get_query_runner", mock_get_query_runner):
            sql = print_cohort_hogql_query(cohort, context, team=self.team)
            insert_cohort_query_actors_into_ch(cohort, team=self.team)

        self.assertIn("person_distinct_id2", sql)
        self.assertIn("argMax(person_id, version) as actor_id", sql)
        self.assertIn("HAVING greaterOrEquals(msd, 1)", sql)
        self.assertIn("max_execution_time=1200", sql)

    def test_print_cohort_hogql_query_preserves_root_ctes_across_union_branches(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test CTE Union Cohort",
            is_static=True,
            query={
                "kind": "HogQLQuery",
                "query": (
                    "WITH matched AS (SELECT person_id, event FROM events) "
                    "SELECT person_id, count() AS msd FROM matched GROUP BY person_id "
                    "UNION ALL "
                    "SELECT person_id, count() AS msd FROM matched GROUP BY person_id"
                ),
            },
        )
        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)

        sql = print_cohort_hogql_query(cohort, context, team=self.team)

        self.assertEqual(sql.lower().count("as actor_id"), 2)
        self.assertIn("union all", sql.lower())
        insert_cohort_query_actors_into_ch(cohort, team=self.team)

    def test_insert_cohort_from_multi_column_aggregating_hogql_query(self):
        p1 = _create_person(
            team_id=self.team.pk,
            distinct_ids=["p1_distinct"],
            properties={"email": "p1@example.com"},
        )
        p2 = _create_person(
            team_id=self.team.pk,
            distinct_ids=["p2_distinct"],
            properties={"email": "p2@example.com"},
        )
        _create_event(team=self.team, event="$pageview", distinct_id="p1_distinct")
        _create_event(team=self.team, event="$pageview", distinct_id="p1_distinct")
        _create_event(team=self.team, event="$pageview", distinct_id="p2_distinct")
        flush_persons_and_events()

        cohort = Cohort.objects.create(
            team=self.team,
            is_static=True,
            name="multi-column hogql cohort",
            query={
                "kind": "HogQLQuery",
                "query": (
                    "SELECT person_id, count() AS msd, any(event) AS domain "
                    "FROM events GROUP BY person_id HAVING msd >= 2"
                ),
            },
        )

        insert_cohort_query_actors_into_ch(cohort, team=self.team)

        rows = sync_execute(
            f"SELECT person_id FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
            {"team_id": self.team.id, "cohort_id": cohort.id},
        )
        self.assertEqual([str(r[0]) for r in rows], [str(p1.uuid)])

        # Also test aggregating distinct_id query from events populates successfully
        cohort_distinct = Cohort.objects.create(
            team=self.team,
            is_static=True,
            name="distinct_id aggregating cohort",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT distinct_id, count() AS n FROM events GROUP BY distinct_id HAVING n >= 2",
            },
        )
        insert_cohort_query_actors_into_ch(cohort_distinct, team=self.team)
        rows_distinct = sync_execute(
            f"SELECT person_id FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
            {"team_id": self.team.id, "cohort_id": cohort_distinct.id},
        )
        self.assertEqual([str(r[0]) for r in rows_distinct], [str(p1.uuid)])

        # Also test plain multi-column distinct_id query from events populates successfully
        cohort_multi = Cohort.objects.create(
            team=self.team,
            is_static=True,
            name="distinct_id multi-column cohort",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT distinct_id, event FROM events",
            },
        )
        insert_cohort_query_actors_into_ch(cohort_multi, team=self.team)
        rows_multi = sync_execute(
            f"SELECT person_id FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
            {"team_id": self.team.id, "cohort_id": cohort_multi.id},
        )
        self.assertCountEqual([str(r[0]) for r in rows_multi], [str(p1.uuid), str(p2.uuid)])

    def test_wrap_select_query_strips_inner_distinct_on_unbounded_query(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Unbounded Distinct Cohort",
            is_static=True,
            query={"kind": "HogQLQuery", "query": "SELECT DISTINCT person_id, event FROM events"},
        )
        context = HogQLContext(team_id=self.team.id, enable_select_queries=True)
        sql = print_cohort_hogql_query(cohort, context, team=self.team)
        self.assertNotIn("DISTINCT", sql)
        self.assertIn("SELECT person_id AS actor_id FROM (SELECT", sql)
        insert_cohort_query_actors_into_ch(cohort, team=self.team)

    def test_wrap_select_query_preserves_inner_distinct_on_bounded_query(self):
        cases = [
            ("SELECT DISTINCT person_id, event FROM events LIMIT 10", ["LIMIT 10"]),
            ("SELECT DISTINCT person_id, event FROM events LIMIT 1 BY event", ["LIMIT 1", "BY events.event"]),
            (
                "(SELECT DISTINCT person_id, event FROM events UNION ALL SELECT DISTINCT person_id, event FROM events) LIMIT 10",
                ["LIMIT 10", "UNION ALL"],
            ),
        ]
        for query_str, expected_tokens in cases:
            with self.subTest(query=query_str):
                cohort = Cohort.objects.create(
                    team=self.team,
                    name=f"Bounded Distinct Cohort {query_str}",
                    is_static=True,
                    query={"kind": "HogQLQuery", "query": query_str},
                )
                context = HogQLContext(team_id=self.team.id, enable_select_queries=True)
                sql = print_cohort_hogql_query(cohort, context, team=self.team)
                self.assertIn("DISTINCT", sql)
                if "UNION ALL" in expected_tokens:
                    self.assertEqual(sql.count("DISTINCT"), 2)
                for token in expected_tokens:
                    self.assertIn(token, sql)
                insert_cohort_query_actors_into_ch(cohort, team=self.team)


class TestAddDuringReplace(BaseTest):
    @parameterized.expand(
        [
            ("replace_in_flight", CohortPopulationMode.REPLACE, True),
            ("append_in_flight", CohortPopulationMode.APPEND, False),
            ("no_replace", None, False),
        ]
    )
    def test_an_add_is_a_quorum_write_only_while_a_replace_runs(
        self, _name: str, mode: str | None, expect_quorum: bool
    ) -> None:
        cohort = _create_cohort(team=self.team, name="static", groups=[], is_static=True)
        person = _create_person(team_id=self.team.pk, distinct_ids=["added"])
        flush_persons_and_events()
        Cohort.objects.filter(pk=cohort.pk).update(is_calculating=mode is not None, pending_population_mode=mode)

        with patch("products.cohorts.backend.models.util.sync_execute") as mock_sync_execute:
            cohort.insert_users_list_by_uuid([str(person.uuid)], team_id=self.team.pk, save_state=False)

        insert_settings = next(
            call.kwargs["settings"]
            for call in mock_sync_execute.call_args_list
            if "INSERT INTO" in call.args[0] and "person_static_cohort" in call.args[0]
        )
        if expect_quorum:
            self.assertEqual(insert_settings, ADD_INSERT_QUORUM_SETTINGS)
        else:
            self.assertEqual(insert_settings, {"async_insert": 1, "wait_for_async_insert": 1})

    def test_a_quorum_add_waits_out_another_inserts_quorum(self) -> None:
        locked = InternalCHQueryError("quorum for previous write", code=CLICKHOUSE_QUORUM_LOCKED_CODE)
        with (
            patch("products.cohorts.backend.models.util.sync_execute", side_effect=[locked, None]) as mock_sync_execute,
            patch("products.cohorts.backend.models.util.time.sleep"),
        ):
            insert_static_cohort([uuid4()], 1, team_id=self.team.pk, quorum=True)

        self.assertEqual(mock_sync_execute.call_count, 2)

    def test_retry_on_clickhouse_code_gives_up_after_last_wait_and_skips_other_codes(self) -> None:
        locked = InternalCHQueryError("quorum for previous write", code=CLICKHOUSE_QUORUM_LOCKED_CODE)
        fn = MagicMock(side_effect=[locked, locked, locked])
        with (
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
            self.assertRaises(InternalCHQueryError),
        ):
            _retry_on_clickhouse_code(fn, code=CLICKHOUSE_QUORUM_LOCKED_CODE, waits=(0.5, 1.5))

        self.assertEqual(fn.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [0.5, 1.5])

        unknown = InternalCHQueryError("unknown insert status", code=CLICKHOUSE_UNKNOWN_STATUS_OF_INSERT_CODE)
        other_fn = MagicMock(side_effect=[unknown])
        with (
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
            self.assertRaises(InternalCHQueryError),
        ):
            _retry_on_clickhouse_code(other_fn, code=CLICKHOUSE_QUORUM_LOCKED_CODE, waits=(0.5, 1.5))

        self.assertEqual(other_fn.call_count, 1)
        mock_sleep.assert_not_called()

    def test_a_quorum_add_raises_retryable_error_when_lock_outlives_waits_and_does_not_retry_319(self) -> None:
        locked = InternalCHQueryError("quorum for previous write", code=CLICKHOUSE_QUORUM_LOCKED_CODE)
        attempts = len(QUORUM_LOCK_RETRY_WAITS_SECONDS) + 1
        with (
            patch(
                "products.cohorts.backend.models.util.sync_execute",
                side_effect=[locked] * attempts,
            ) as mock_sync_execute,
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
            patch("products.cohorts.backend.models.util.logger.warning") as mock_warning,
            self.assertRaises(StaticCohortQuorumLocked),
        ):
            insert_static_cohort([uuid4()], 1, team_id=self.team.pk, quorum=True)

        self.assertEqual(mock_sync_execute.call_count, attempts)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [0.5, 1.5, 2, 3])
        mock_warning.assert_called_once_with(
            "static_cohort_quorum_lock_exhausted",
            cohort_id=1,
            team_id=self.team.pk,
            person_count=1,
            error_code=CLICKHOUSE_QUORUM_LOCKED_CODE,
        )

        unknown = InternalCHQueryError("unknown insert status", code=CLICKHOUSE_UNKNOWN_STATUS_OF_INSERT_CODE)
        with (
            patch("products.cohorts.backend.models.util.sync_execute", side_effect=[unknown]) as mock_sync_execute,
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
            self.assertRaises(StaticCohortQuorumLocked),
        ):
            insert_static_cohort([uuid4()], 1, team_id=self.team.pk, quorum=True)

        self.assertEqual(mock_sync_execute.call_count, 1)
        mock_sleep.assert_not_called()

    def test_replace_insert_retries_286_only_on_quorum_branch_and_not_319(self) -> None:
        cohort = Cohort.objects.create(
            team=self.team,
            name="replace 286 retry",
            is_static=True,
            query={"kind": "HogQLQuery", "query": "SELECT id FROM persons"},
        )
        marker = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
        locked = InternalCHQueryError("quorum for previous write", code=CLICKHOUSE_QUORUM_LOCKED_CODE)
        with (
            patch(
                "products.cohorts.backend.models.util.sync_execute",
                side_effect=[locked, locked, 5],
            ) as mock_sync_execute,
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
        ):
            written = insert_cohort_query_actors_into_ch(cohort, team=self.team, replace_marker=marker)

        self.assertEqual(written, 5)
        self.assertEqual(mock_sync_execute.call_count, 3)
        self.assertEqual(
            [c.args[0] for c in mock_sleep.call_args_list], list(REPLACE_INSERT_QUORUM_LOCK_RETRY_WAITS_SECONDS)
        )

        unknown = InternalCHQueryError("unknown insert status", code=CLICKHOUSE_UNKNOWN_STATUS_OF_INSERT_CODE)
        with (
            patch("products.cohorts.backend.models.util.sync_execute", side_effect=[unknown]) as mock_sync_execute,
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
            self.assertRaises(InternalCHQueryError),
        ):
            insert_cohort_query_actors_into_ch(cohort, team=self.team, replace_marker=marker)

        self.assertEqual(mock_sync_execute.call_count, 1)
        mock_sleep.assert_not_called()

        with (
            patch("products.cohorts.backend.models.util.sync_execute", side_effect=[locked]) as mock_sync_execute,
            patch("products.cohorts.backend.models.util.time.sleep") as mock_sleep,
            self.assertRaises(InternalCHQueryError),
        ):
            insert_cohort_query_actors_into_ch(cohort, team=self.team)

        self.assertEqual(mock_sync_execute.call_count, 1)
        mock_sleep.assert_not_called()

    def test_append_query_after_failed_first_replace_ignores_lingering_replace_row(self) -> None:
        run = uuid4().hex[:8]
        person = create_person(
            team=self.team, distinct_ids=[f"{run}-append"], properties={"tag": f"{run}-in"}, uuid=uuid4()
        )
        flush_persons_and_events()
        cohort = Cohort.objects.create(
            team=self.team,
            name="append after failed first replace",
            is_static=True,
            query={"kind": "HogQLQuery", "query": f"SELECT id FROM persons WHERE properties.tag = '{run}-in'"},
        )
        attempt_marker = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
        sync_execute(
            f"INSERT INTO {PERSON_STATIC_COHORT_TABLE} (id, person_id, cohort_id, team_id, _timestamp, _offset) VALUES",
            [(uuid4(), person.uuid, cohort.pk, self.team.pk, attempt_marker, REPLACE_ROW_OFFSET)],
        )

        written = insert_cohort_query_actors_into_ch(cohort, team=self.team)
        self.assertEqual(written, 1)
        delete_failed_replace_attempt_rows(
            cohort.pk, team_id=self.team.pk, from_marker=attempt_marker, to_marker=attempt_marker
        )

        remaining_rows = sync_execute(
            f"SELECT person_id, _offset FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
            {"team_id": self.team.pk, "cohort_id": cohort.pk},
        )
        self.assertEqual([(str(pid), offset) for pid, offset in remaining_rows], [(str(person.uuid), 0)])

    def test_append_copy_after_failed_first_replace_ignores_lingering_replace_row(self) -> None:
        member = create_person(team=self.team, distinct_ids=["kept-member"], uuid=uuid4())
        unkept = create_person(team=self.team, distinct_ids=["failed-replace-only"], uuid=uuid4())
        flush_persons_and_events()
        cohort = _create_cohort(team=self.team, name="copy after failed first replace", groups=[], is_static=True)
        attempt_marker = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
        insert_static_cohort([member.uuid], cohort.pk, team_id=self.team.pk)
        sync_execute(
            f"INSERT INTO {PERSON_STATIC_COHORT_TABLE} (id, person_id, cohort_id, team_id, _timestamp, _offset) VALUES",
            [(uuid4(), unkept.uuid, cohort.pk, self.team.pk, attempt_marker, REPLACE_ROW_OFFSET)],
        )

        counted, any_resolved = _copy_static_cohort_rows_to_pg(cohort, team_id=self.team.pk, written_since=None)

        self.assertEqual((counted, any_resolved), (1, True))
        self.assertEqual(list_cohort_member_ids(self.team.pk, cohort.pk), [member.id])

    def test_delete_failed_replace_attempt_rows_keeps_other_cohorts_rows_at_same_marker(self) -> None:
        cohort = _create_cohort(team=self.team, name="failed replace cohort", groups=[], is_static=True)
        other_cohort = _create_cohort(team=self.team, name="other cohort same marker", groups=[], is_static=True)
        p1 = create_person(team=self.team, distinct_ids=["p1-same-marker"], uuid=uuid4())
        p2 = create_person(team=self.team, distinct_ids=["p2-same-marker"], uuid=uuid4())
        flush_persons_and_events()
        marker = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
        sync_execute(
            f"INSERT INTO {PERSON_STATIC_COHORT_TABLE} (id, person_id, cohort_id, team_id, _timestamp, _offset) VALUES",
            [
                (uuid4(), p1.uuid, cohort.pk, self.team.pk, marker, REPLACE_ROW_OFFSET),
                (uuid4(), p2.uuid, other_cohort.pk, self.team.pk, marker, REPLACE_ROW_OFFSET),
            ],
        )

        delete_failed_replace_attempt_rows(cohort.pk, team_id=self.team.pk, from_marker=marker, to_marker=marker)

        cohort_rows = sync_execute(
            f"SELECT person_id FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
            {"team_id": self.team.pk, "cohort_id": cohort.pk},
        )
        other_rows = sync_execute(
            f"SELECT person_id, _offset FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
            {"team_id": self.team.pk, "cohort_id": other_cohort.pk},
        )
        self.assertEqual(cohort_rows, [])
        self.assertEqual([(str(pid), offset) for pid, offset in other_rows], [(str(p2.uuid), REPLACE_ROW_OFFSET)])


class TestGetNestedCohortIds(BaseTest):
    def test_no_cohort_references(self):
        cohort = _create_cohort(
            team=self.team,
            name="leaf",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )
        assert get_nested_cohort_ids(cohort) == set()

    def test_single_cohort_reference(self):
        inner = _create_cohort(
            team=self.team,
            name="inner",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )
        outer = _create_cohort(
            team=self.team,
            name="outer",
            groups=[{"properties": [{"key": "id", "value": inner.pk, "type": "cohort"}]}],
        )
        assert get_nested_cohort_ids(outer) == {inner.pk}

    def test_multiple_cohort_references(self):
        a = _create_cohort(
            team=self.team,
            name="a",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )
        b = _create_cohort(
            team=self.team,
            name="b",
            groups=[{"properties": [{"key": "name", "value": "test2", "type": "person"}]}],
        )
        parent = _create_cohort(
            team=self.team,
            name="parent",
            groups=[
                {
                    "properties": [
                        {"key": "id", "value": a.pk, "type": "cohort"},
                        {"key": "id", "value": b.pk, "type": "cohort"},
                    ]
                }
            ],
        )
        assert get_nested_cohort_ids(parent) == {a.pk, b.pk}

    def test_invalid_value_skipped(self):
        cohort = _create_cohort(
            team=self.team,
            name="bad-ref",
            groups=[{"properties": [{"key": "id", "value": "not-a-number", "type": "cohort"}]}],
        )
        assert get_nested_cohort_ids(cohort) == set()

    def test_mixed_property_types(self):
        inner = _create_cohort(
            team=self.team,
            name="inner",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )
        outer = _create_cohort(
            team=self.team,
            name="mixed",
            groups=[
                {
                    "properties": [
                        {"key": "email", "value": "a@a.com", "type": "person"},
                        {"key": "id", "value": inner.pk, "type": "cohort"},
                    ]
                }
            ],
        )
        assert get_nested_cohort_ids(outer) == {inner.pk}


class TestDependentCohorts(BaseTest):
    def test_dependent_cohorts_for_simple_cohort(self):
        cohort = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        self.assertEqual(get_all_cohort_dependencies(cohort), [])

    def test_dependent_cohorts_for_nested_cohort(self):
        cohort1 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        cohort2 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "id", "value": cohort1.pk, "type": "cohort"}]}],
        )

        self.assertEqual(get_all_cohort_dependencies(cohort1), [])
        self.assertEqual(get_all_cohort_dependencies(cohort2), [cohort1])

    def test_dependent_cohorts_stop_traversal_at_static_root_cohort(self) -> None:
        cohort1 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        static_cohort = _create_cohort(
            team=self.team,
            name="static-cohort",
            groups=[{"properties": [{"key": "id", "value": cohort1.pk, "type": "cohort"}]}],
            is_static=True,
        )

        self.assertEqual(get_all_cohort_dependencies(static_cohort, stop_traversal_at_static=True), [])

    def test_dependent_cohorts_for_deeply_nested_cohort(self):
        cohort1 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        cohort2 = _create_cohort(
            team=self.team,
            name="cohort2",
            groups=[{"properties": [{"key": "id", "value": cohort1.pk, "type": "cohort"}]}],
        )

        cohort3 = _create_cohort(
            team=self.team,
            name="cohort3",
            groups=[
                {
                    "properties": [
                        {
                            "key": "id",
                            "value": cohort2.pk,
                            "type": "cohort",
                            "negation": True,
                        }
                    ]
                }
            ],
        )

        self.assertEqual(get_all_cohort_dependencies(cohort1), [])
        self.assertEqual(get_all_cohort_dependencies(cohort2), [cohort1])
        self.assertEqual(get_all_cohort_dependencies(cohort3), [cohort2, cohort1])

    def test_dependent_cohorts_for_circular_nested_cohort(self):
        cohort1 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        cohort2 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "id", "value": cohort1.pk, "type": "cohort"}]}],
        )

        cohort3 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[
                {
                    "properties": [
                        {
                            "key": "id",
                            "value": cohort2.pk,
                            "type": "cohort",
                            "negation": True,
                        }
                    ]
                }
            ],
        )

        cohort1.groups = [{"properties": [{"key": "id", "value": cohort3.pk, "type": "cohort"}]}]
        cohort1.save()

        self.assertEqual(get_all_cohort_dependencies(cohort3), [cohort2, cohort1])
        self.assertEqual(get_all_cohort_dependencies(cohort2), [cohort1, cohort3])
        self.assertEqual(get_all_cohort_dependencies(cohort1), [cohort3, cohort2])

    def test_dependent_cohorts_for_complex_nested_cohort(self):
        cohort1 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        cohort2 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[
                {
                    "properties": [
                        {"key": "name", "value": "test2", "type": "person"},
                        {"key": "id", "value": cohort1.pk, "type": "cohort"},
                    ]
                }
            ],
        )

        cohort3 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[
                {
                    "properties": [
                        {"key": "name", "value": "test3", "type": "person"},
                        {
                            "key": "id",
                            "value": cohort2.pk,
                            "type": "cohort",
                            "negation": True,
                        },
                    ]
                }
            ],
        )

        cohort4 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[
                {
                    "properties": [
                        {
                            "key": "id",
                            "value": cohort1.pk,
                            "type": "cohort",
                            "negation": True,
                        }
                    ]
                }
            ],
        )

        cohort5 = _create_cohort(
            team=self.team,
            name="cohort4",
            groups=[
                {
                    "properties": [
                        {
                            "key": "id",
                            "value": cohort2.pk,
                            "type": "cohort",
                            "negation": True,
                        },
                        {
                            "key": "id",
                            "value": cohort4.pk,
                            "type": "cohort",
                            "negation": True,
                        },
                    ]
                }
            ],
        )

        self.assertEqual(get_all_cohort_dependencies(cohort1), [])
        self.assertEqual(get_all_cohort_dependencies(cohort2), [cohort1])
        self.assertEqual(get_all_cohort_dependencies(cohort3), [cohort2, cohort1])
        self.assertEqual(get_all_cohort_dependencies(cohort4), [cohort1])
        self.assertCountEqual(get_all_cohort_dependencies(cohort5), [cohort4, cohort1, cohort2])

    def test_dependent_cohorts_ignore_invalid_ids(self):
        cohort1 = _create_cohort(
            team=self.team,
            name="cohort1",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )

        cohort2 = _create_cohort(
            team=self.team,
            name="cohort2",
            groups=[
                {
                    "properties": [
                        {"key": "id", "value": cohort1.pk, "type": "cohort"},
                        {"key": "id", "value": "invalid-key", "type": "cohort"},
                    ]
                }
            ],
        )

        cohort3 = _create_cohort(
            team=self.team,
            name="cohorte",
            groups=[
                {
                    "properties": [
                        {"key": "id", "value": cohort2.pk, "type": "cohort"},
                        {"key": "id", "value": "invalid-key", "type": "cohort"},
                    ]
                }
            ],
        )

        self.assertEqual(get_all_cohort_dependencies(cohort2), [cohort1])
        self.assertEqual(get_all_cohort_dependencies(cohort3), [cohort2, cohort1])


class TestSortCohortsTopologically(BaseTest):
    def test_sort_cohorts_topologically_with_missing_cohort(self):
        cohort = _create_cohort(
            team=self.team,
            name="cohort_with_missing_ref",
            groups=[{"properties": [{"key": "id", "value": MISSING_COHORT_ID, "type": "cohort"}]}],
        )

        cohort_ids = {cohort.pk}
        seen_cohorts_cache: dict[int, CohortOrEmpty] = {cohort.pk: cohort}

        result = sort_cohorts_topologically(cohort_ids, seen_cohorts_cache)

        self.assertEqual(result, [cohort.pk])

    def test_sort_cohorts_topologically_with_missing_cohort_in_cache(self):
        cohort = _create_cohort(
            team=self.team,
            name="cohort_with_missing_ref",
            groups=[{"properties": [{"key": "id", "value": MISSING_COHORT_ID, "type": "cohort"}]}],
        )

        dependent_cohorts = get_all_cohort_dependencies(cohort)
        all_cohort_ids = {dep.id for dep in dependent_cohorts}
        all_cohort_ids.add(cohort.id)

        seen_cohorts_cache: dict[int, CohortOrEmpty] = {dep.id: dep for dep in dependent_cohorts}
        seen_cohorts_cache[cohort.id] = cohort

        result = sort_cohorts_topologically(all_cohort_ids, seen_cohorts_cache)

        self.assertEqual(result, [cohort.pk])

    @parameterized.expand([("all",), ("in_cohort",)])
    def test_sort_cohorts_topologically_skips_non_numeric_cohort_reference(self, value):
        bad = _create_cohort(
            team=self.team,
            name="cohort_with_non_numeric_ref",
            groups=[{"properties": [{"key": "id", "value": value, "type": "cohort"}]}],
        )
        dependent = _create_cohort(
            team=self.team,
            name="cohort_referencing_bad_cohort",
            groups=[{"properties": [{"key": "id", "value": bad.pk, "type": "cohort"}]}],
        )
        seen_cohorts_cache: dict[int, CohortOrEmpty] = {bad.pk: bad, dependent.pk: dependent}

        result = sort_cohorts_topologically({bad.pk, dependent.pk}, seen_cohorts_cache)

        self.assertEqual(result, [bad.pk, dependent.pk])


class TestParseErrorCode(BaseTest):
    @parameterized.expand(
        [
            ("capacity", "ClickHouseAtCapacity", CohortErrorCode.CAPACITY),
            ("socket_timeout", "SocketTimeoutError", CohortErrorCode.INTERRUPTED),
            ("query_timeout", "ClickHouseQueryTimeOut", CohortErrorCode.TIMEOUT),
            ("estimated_timeout", "EstimatedQueryExecutionTimeTooLong", CohortErrorCode.TIMEOUT),
            ("memory_limit", "ClickHouseQueryMemoryLimitExceeded", CohortErrorCode.MEMORY_LIMIT),
            ("query_size", "QuerySizeExceeded", CohortErrorCode.QUERY_SIZE),
            ("pydantic_validation", "PydanticValidationError", CohortErrorCode.VALIDATION_ERROR),
            ("drf_validation", "DRFValidationError", CohortErrorCode.VALIDATION_ERROR),
            ("value_error", "ValueError", CohortErrorCode.UNKNOWN),
            ("clickhouse_regex", "ClickHouseRegexError", CohortErrorCode.INVALID_REGEX),
            ("clickhouse_memory", "ClickHouseMemoryError", CohortErrorCode.MEMORY_LIMIT),
            ("clickhouse_too_many_bytes", "ClickHouseTooManyBytesError", CohortErrorCode.DATA_LIMIT),
            ("clickhouse_timeout", "ClickHouseTimeoutError", CohortErrorCode.TIMEOUT),
            ("clickhouse_type", "ClickHouseTypeError", CohortErrorCode.INCOMPATIBLE_TYPES),
            ("generic_exception", "Exception", CohortErrorCode.UNKNOWN),
            ("clickhouse_null_code_name", "CHQueryErrorS3Error", CohortErrorCode.UNKNOWN),
            ("population_claim_incomplete", "PopulationClaimIncomplete", CohortErrorCode.POPULATION_CLAIM_INCOMPLETE),
        ]
    )
    def test_parse_error_code(self, _name: str, exception_type: str, expected_code: str):
        exception = self._create_exception(exception_type)
        result = parse_error_code(exception)
        self.assertEqual(result, expected_code)

    def _create_exception(self, exception_type: str) -> Exception:
        simple_exceptions: dict[str, type[Exception]] = {
            "ClickHouseAtCapacity": ClickHouseAtCapacity,
            "SocketTimeoutError": SocketTimeoutError,
            "ClickHouseQueryTimeOut": ClickHouseQueryTimeOut,
            "ClickHouseQueryMemoryLimitExceeded": ClickHouseQueryMemoryLimitExceeded,
            "QuerySizeExceeded": ClickHouseQuerySizeExceeded,
            "DRFValidationError": DRFValidationError,
            "PopulationClaimIncomplete": PopulationClaimIncomplete,
            "ValueError": ValueError,
            "Exception": Exception,
        }

        if exception_type in simple_exceptions:
            return simple_exceptions[exception_type]("test")

        if exception_type == "CHQueryErrorS3Error":
            return CHQueryErrorS3Error("test", code=499)

        if exception_type == "EstimatedQueryExecutionTimeTooLong":
            return ClickHouseEstimatedQueryExecutionTimeTooLong()

        if exception_type == "PydanticValidationError":
            try:

                class TestModel(BaseModel):
                    value: int

                TestModel(value="not_an_int")
            except PydanticValidationError as e:
                return e
            raise AssertionError("Expected PydanticValidationError")

        clickhouse_code_names = {
            "ClickHouseRegexError": "CANNOT_COMPILE_REGEXP",
            "ClickHouseMemoryError": "MEMORY_LIMIT_EXCEEDED",
            "ClickHouseTooManyBytesError": "TOO_MANY_BYTES",
            "ClickHouseTimeoutError": "TIMEOUT_EXCEEDED",
            "ClickHouseTypeError": "NO_COMMON_TYPE",
        }

        if exception_type in clickhouse_code_names:
            exc = Exception("test")
            exc.code_name = clickhouse_code_names[exception_type]  # type: ignore
            return exc

        raise ValueError(f"Unknown exception type: {exception_type}")


class TestGetFriendlyErrorMessage(SimpleTestCase):
    @parameterized.expand(
        [
            (CohortErrorCode.CAPACITY, "system was busy"),
            (CohortErrorCode.INTERRUPTED, "interrupted"),
            (CohortErrorCode.TIMEOUT, "terminated for taking too long"),
            (CohortErrorCode.MEMORY_LIMIT, "terminated for using too much memory"),
            (CohortErrorCode.DATA_LIMIT, "reading too much data"),
            (CohortErrorCode.QUERY_SIZE, "query that was too large"),
            (CohortErrorCode.VALIDATION_ERROR, "an error occurred"),
            (CohortErrorCode.INVALID_REGEX, "invalid regular expression"),
            (CohortErrorCode.INCOMPATIBLE_TYPES, "an error occurred"),
            (CohortErrorCode.NO_PROPERTIES, "no matching criteria"),
            (CohortErrorCode.FLAG_EVALUATION_FAILED, "couldn't evaluate the feature flag"),
            (CohortErrorCode.POPULATION_CLAIM_INCOMPLETE, "request timestamp is missing"),
            (CohortErrorCode.UNKNOWN, "an error occurred"),
        ]
    )
    def test_get_friendly_error_message(self, error_code: str, expected_substring: str):
        message = get_friendly_error_message(error_code)
        assert message is not None
        self.assertIn(expected_substring, message.lower())

    @parameterized.expand(
        [
            (CohortErrorCode.CAPACITY, "system was busy"),
            (CohortErrorCode.INTERRUPTED, "interrupted"),
        ]
    )
    def test_get_friendly_error_message_drops_the_retry_promise_when_nothing_will_retry(
        self, error_code: str, expected_substring: str
    ):
        message = get_friendly_error_message(error_code, will_retry=False)
        assert message is not None
        self.assertIn(expected_substring, message.lower())
        # Only the dynamic recalculation scheduler retries, so a cohort it never picks up must not
        # be told to wait for one.
        self.assertNotIn("automatically retry", message.lower())
        self.assertIn("automatically retry", ERROR_CODE_MESSAGES[error_code].lower())

    def test_get_friendly_error_message_none(self):
        self.assertIsNone(get_friendly_error_message(None))

    def test_get_friendly_error_message_unknown_code(self):
        message = get_friendly_error_message("some_unknown_code")
        assert message is not None
        self.assertIn("an error occurred", message.lower())


class TestRecalculationErrorRecovery(BaseTest):
    def test_original_error_surfaces_when_recovery_history_save_fails(self):
        # When Postgres drops the connection mid-recalculation, the error-recovery history.save
        # fails too. The recovery path must reconnect, retry the bookkeeping, and still let the real
        # calculation error propagate instead of a cascading "connection is closed" masking it.
        cohort = _create_cohort(
            team=self.team,
            name="c",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )
        real_error = RuntimeError("real root cause")
        mock_history = MagicMock()
        # Both the initial save and the post-reconnect retry fail, exercising the swallow path.
        mock_history.save.side_effect = OperationalError("the connection is closed")

        with (
            patch(
                "products.cohorts.backend.models.util.CohortCalculationHistory.objects.create",
                return_value=mock_history,
            ),
            patch(
                "products.cohorts.backend.models.util._recalculate_cohortpeople_for_team_hogql",
                side_effect=real_error,
            ),
            # Patch connections so the reconnect doesn't close the real test transaction's connection.
            patch("products.cohorts.backend.models.util.connections") as mock_connections,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                _recalculate_cohortpeople_for_team(cohort, 0, self.team)

        self.assertIs(ctx.exception, real_error)
        assert mock_history.save.call_count == 2
        mock_connections[DEFAULT_DB_ALIAS].close.assert_called_once()

    def test_original_error_surfaces_when_reset_calculating_save_fails(self):
        # calculate_people_ch's finally block resets is_calculating on the same connection the recovery
        # bookkeeping save uses. If that reset write hits the dropped connection it must not raise out of
        # finally and mask the real calculation error - it runs through the same reconnect-and-retry.
        cohort = _create_cohort(
            team=self.team,
            name="c",
            groups=[{"properties": [{"key": "name", "value": "test", "type": "person"}]}],
        )
        real_error = RuntimeError("real root cause")

        with (
            patch(
                "products.cohorts.backend.models.util.recalculate_cohortpeople",
                side_effect=real_error,
            ),
            # The is_calculating reset write fails on the dropped connection, initial attempt and retry.
            patch.object(
                Cohort,
                "_safe_reset_calculating_state",
                side_effect=OperationalError("the connection is closed"),
            ) as mock_reset,
            # Patch connections so the reconnect doesn't close the real test transaction's connection.
            patch("products.cohorts.backend.models.util.connections") as mock_connections,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                cohort.calculate_people_ch(pending_version=0)

        self.assertIs(ctx.exception, real_error)
        assert mock_reset.call_count == 2
        mock_connections[DEFAULT_DB_ALIAS].close.assert_called_once()

    def test_is_static_cohort_replace_enabled_keys_project_group_by_team_uuid(self) -> None:
        from products.cohorts.backend.models.util import is_static_cohort_replace_enabled

        with patch("posthog.ph_client.get_feature_flag_or_none", return_value=True) as mock_flag:
            self.assertTrue(is_static_cohort_replace_enabled(self.team))

        mock_flag.assert_called_once_with(
            "static-cohort-replace-on-recalc",
            str(self.team.uuid),
            groups={"organization": str(self.team.organization_id), "project": str(self.team.uuid)},
            group_properties={
                "organization": {"id": str(self.team.organization_id)},
                "project": {"id": self.team.id, "uuid": str(self.team.uuid)},
            },
            send_feature_flag_events=False,
        )
