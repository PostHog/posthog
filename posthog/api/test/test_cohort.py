import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Optional
from uuid import uuid4

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    QueryMatchingTest,
    _create_event,
    _create_person,
    flush_persons_and_events,
    setup_test_organization_team_and_user,
)
from unittest import mock
from unittest.mock import ANY, MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.test.client import Client
from django.utils import timezone

from parameterized import param, parameterized
from rest_framework import status

from posthog.schema import PersonsOnEventsMode, PropertyOperator

from posthog.hogql.database.schema.flag_evaluations import FLAG_EVALUATIONS_COMPLETE_DAYS

from posthog.api.cohort import (
    COHORT_USED_IN_PAGE_SIZE,
    AddPersonsToStaticCohortRequestSerializer,
    CohortCalculationHistorySerializer,
    CohortFilters,
    CohortSerializer,
    CohortViewSet,
    _criteria_edit_queues_behavioral_run,
    flag_call_criterion_shape_problem,
    generate_cohort_filter_bytecode,
)
from posthog.clickhouse.client.execute import sync_execute
from posthog.constants import AvailableFeature
from posthog.models import User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.async_deletion.async_deletion import AsyncDeletion, DeletionType
from posthog.models.event.new_events_schema import use_new_events_schema
from posthog.models.file_system.file_system import FileSystem
from posthog.models.instance_setting import override_instance_config
from posthog.models.person.util import get_person_by_id
from posthog.models.property import BehavioralPropertyType, Property
from posthog.models.team.team import Team
from posthog.redis import get_client as get_redis_client
from posthog.tasks.calculate_cohort import (
    calculate_cohort_ch,
    calculate_cohort_from_list,
    get_cohort_calculation_candidates_queryset,
    increment_version_and_enqueue_calculate_cohort,
    insert_cohort_from_filters,
)
from posthog.test.db_context_capturing import capture_db_queries
from posthog.test.persons import create_person

from products.access_control.backend.facade.testing import create_access_control
from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.models.backfill import CohortBackfillKind, CohortBackfillTrigger
from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
from products.cohorts.backend.models.cohort import (
    DEFAULT_COHORT_INSERT_BATCH_SIZE,
    Cohort,
    CohortPopulationMode,
    CohortType,
)
from products.cohorts.backend.models.dependencies import cohort_backfill_pending_key, find_behavioral_cohorts
from products.cohorts.backend.models.team_access import (
    RealtimeCohortAccessPurpose,
    RealtimeCohortLevel,
    RealtimeCohortTeamAccess,
)
from products.cohorts.backend.models.util import (
    CLICKHOUSE_QUORUM_LOCKED_CODE,
    CLICKHOUSE_UNKNOWN_STATUS_OF_INSERT_CODE,
    CohortErrorCode,
    count_cohort_members,
    list_cohort_member_ids,
)
from products.experiments.backend.facade.testing import create_experiment, create_saved_metric, link_saved_metric
from products.exports.backend.api.test.test_exports import TestExportMixin
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.product_analytics.backend.facade.models import Insight
from products.surveys.backend.models import Survey
from products.workflows.backend.facade.testing import create_workflow_for_test

from ee.clickhouse.materialized_columns.analyze import materialize


def _cohort_member_uuids(team_id: int, cohort: Cohort) -> set[str]:
    """Resolve a cohort's members to their person UUIDs via personhog."""
    member_ids = list_cohort_member_ids(team_id=team_id, cohort_id=cohort.pk)
    uuids: set[str] = set()
    for pid in member_ids:
        person = get_person_by_id(team_id, pid)
        if person is not None:
            uuids.add(str(person.uuid))
    return uuids


def _cohort_member_distinct_ids(team_id: int, cohort: Cohort) -> set[str]:
    """Resolve a cohort's members to the union of their distinct IDs via personhog."""
    member_ids = list_cohort_member_ids(team_id=team_id, cohort_id=cohort.pk)
    distinct_ids: set[str] = set()
    for pid in member_ids:
        person = get_person_by_id(team_id, pid)
        if person is not None:
            distinct_ids.update(person.distinct_ids)
    return distinct_ids


_FLAG_CALLED_ANY_FLAG_CRITERION = {
    "key": "$feature_flag_called",
    "type": "behavioral",
    "value": "performed_event",
    "event_type": "events",
    "time_value": 30,
    "time_interval": "day",
}
_FLAG_KEY_FILTER = {"key": "$feature_flag", "type": "event", "value": "beta-feature", "operator": "exact"}
_FLAG_CALLED_CRITERION = {**_FLAG_CALLED_ANY_FLAG_CRITERION, "event_filters": [_FLAG_KEY_FILTER]}
_PAGEVIEW_CRITERION = {**_FLAG_CALLED_ANY_FLAG_CRITERION, "key": "$pageview"}


def _pageview_with_hogql_filter(expression: str) -> dict[str, Any]:
    return {**_PAGEVIEW_CRITERION, "event_filters": [{"key": expression, "type": "hogql"}]}


_FLAG_CALLED_PAST_RETENTION_CRITERION = {**_FLAG_CALLED_CRITERION, "time_value": 180}
_PERSON_EMAIL_CRITERION = {"key": "email", "type": "person", "value": "person@example.com", "operator": "exact"}
_FLAG_CALLED_UNRESOLVABLE_CRITERION = {
    **_FLAG_CALLED_CRITERION,
    "event_filters": [_FLAG_KEY_FILTER, {"key": "goe_0.properties.plan = 'pro'", "type": "hogql"}],
}
# The rewrite swaps the flag-call subquery and then can't resolve it, because flag_evaluations stores no group properties.
_PAGEVIEW_WITH_UNRESOLVABLE_FLAG_CALLS_CRITERION = _pageview_with_hogql_filter(
    "distinct_id IN (SELECT distinct_id FROM events WHERE event = '$feature_flag_called' "
    "AND properties.$feature_flag = 'beta-feature' AND timestamp > now() - INTERVAL 7 DAY "
    "AND goe_0.properties.plan = 'pro')"
)
_PAGEVIEW_WITH_HOGQL_FILTER_CRITERION = _pageview_with_hogql_filter("properties.plan = 'pro'")
_FLAG_CALLED_MULTIPLE_TIMES_ZERO_CRITERION = {
    **_FLAG_CALLED_CRITERION,
    "value": "performed_event_multiple",
    "operator": "gte",
    "operator_value": 0,
}
_HIDDEN_EVENT_REFUSAL = "its data is moving"
_FLAG_CALL_TYPE_REFUSAL = "can use this event"
_FLAG_CALL_WINDOW_REFUSAL = "90 days or less"
_FLAG_CALL_KEY_REFUSAL = '"Feature flag" equals'
_FLAG_CALL_COMPILE_REFUSAL = "can't calculate this criterion"
_FLAG_CALL_FILTER_REFUSAL = "instead of a SQL expression"
_FLAG_CALL_SQL_EXPRESSION_REFUSAL = "on another criterion"
_REALTIME_CRITERIA_REFUSAL = "Real-time is on for this cohort"


class TestCohort(TestExportMixin, ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    # select all queries for snapshots
    def capture_select_queries(self):
        return self.capture_queries_startswith(("INSERT INTO cohortpeople", "SELECT", "ALTER", "select", "DELETE"))

    def _get_cohort_activity(
        self,
        flag_id: Optional[int] = None,
        team_id: Optional[int] = None,
        expected_status: int = status.HTTP_200_OK,
    ):
        if team_id is None:
            team_id = self.team.id

        if flag_id:
            url = f"/api/projects/{team_id}/cohorts/{flag_id}/activity"
        else:
            url = f"/api/projects/{team_id}/cohorts/activity"

        activity = self.client.get(url)
        self.assertEqual(activity.status_code, expected_status)
        return activity.json()

    def assert_cohort_activity(self, cohort_id: Optional[int], expected: list[dict]):
        activity_response = self._get_cohort_activity(cohort_id)

        activity: list[dict] = activity_response["results"]
        for item in activity:
            item.pop("id", None)
            for envelope_key in ("is_system", "was_impersonated", "client"):
                item.pop(envelope_key, None)
        self.maxDiff = None

        # Sort 'changes' lists for order-insensitive comparison
        for item in activity:
            if "detail" in item and item["detail"].get("changes") is not None:
                item["detail"]["changes"].sort(key=lambda x: x.get("field", ""))
        for item in expected:
            if "detail" in item and item["detail"].get("changes") is not None:
                item["detail"]["changes"].sort(key=lambda x: x.get("field", ""))

        assert activity == expected

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_increment_cohort(self, mock_calculate_cohort_ch):
        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            name="cohort1",
            pending_version=None,
            is_static=False,
            is_calculating=False,
            deleted=False,
        )

        assert cohort1 in get_cohort_calculation_candidates_queryset()

        increment_version_and_enqueue_calculate_cohort(cohort1, initiating_user=None)
        cohort1.refresh_from_db()
        assert cohort1.pending_version == 1
        assert cohort1.is_calculating is True
        assert cohort1 not in get_cohort_calculation_candidates_queryset()

        increment_version_and_enqueue_calculate_cohort(cohort1, initiating_user=None)
        cohort1.refresh_from_db()
        assert cohort1.pending_version == 2
        assert cohort1.is_calculating is True
        assert cohort1 not in get_cohort_calculation_candidates_queryset()

        increment_version_and_enqueue_calculate_cohort(cohort1, initiating_user=None)
        cohort1.refresh_from_db()
        assert cohort1.pending_version == 3
        assert cohort1.is_calculating is True
        assert cohort1 not in get_cohort_calculation_candidates_queryset()

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_ch.delay",
        side_effect=calculate_cohort_ch,
    )
    @patch("products.cohorts.backend.models.util.sync_execute", side_effect=sync_execute)
    def test_creating_update_and_calculating(
        self, patch_sync_execute, patch_calculate_cohort, patch_capture, patch_on_commit
    ):
        self.team.app_urls = ["http://somewebsite.com"]
        self.team.save()
        create_person(team=self.team, properties={"team_id": 5})
        create_person(team=self.team, properties={"team_id": 6})

        # Make sure the endpoint works with and without the trailing slash
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": [{"properties": {"team_id": "5"}}]},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["created_by"]["id"], self.user.pk)
        self.assertEqual(patch_calculate_cohort.call_count, 1)
        self.assertEqual(patch_capture.call_count, 1)

        # Assert analytics are sent
        patch_capture.assert_called_with(
            self.user,
            "cohort created",
            {
                "filters": ANY,
                "name_length": 8,
                "deleted": False,
                "is_static": False,
                "cohort_type": "realtime",
                "condition_type": {
                    "person_properties": True,
                    "behavioral": False,
                    "lifecycle": False,
                    "cohorts": False,
                },
                "realtime_enabled": False,
                "realtime_level": "off",
            },
            team=ANY,
            request=ANY,
        )

        leaf = patch_capture.call_args[0][2]["filters"]["values"][0]["values"][0]
        self.assertEqual((leaf["key"], leaf["operator"], leaf["value"]), ("team_id", "exact", "5"))

        with self.capture_queries_startswith("INSERT INTO cohortpeople") as insert_statements:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{response.json()['id']}",
                data={
                    "name": "whatever2",
                    "description": "A great cohort!",
                    "groups": [{"properties": {"team_id": "6"}}],
                    "created_by": "something something",
                    "last_calculation": "some random date",
                    "errors_calculating": 100,
                    "deleted": False,
                },
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertLessEqual(
                {"name": "whatever2", "description": "A great cohort!"}.items(),
                response.json().items(),
            )
            self.assertEqual(patch_calculate_cohort.call_count, 2)

            self.assertIn(f" user_id:{self.user.id} ", insert_statements[0])

        # Assert analytics are sent
        patch_capture.assert_called_with(
            self.user,
            "cohort updated",
            {
                "filters": ANY,
                "name_length": 9,
                "deleted": False,
                "is_static": False,
                "cohort_type": "realtime",
                "condition_type": {
                    "person_properties": True,
                    "behavioral": False,
                    "lifecycle": False,
                    "cohorts": False,
                },
                "realtime_enabled": False,
                "realtime_level": "off",
                "updated_by_creator": True,
            },
            team=ANY,
            request=ANY,
        )

        leaf = patch_capture.call_args[0][2]["filters"]["values"][0]["values"][0]
        self.assertEqual((leaf["key"], leaf["operator"], leaf["value"]), ("team_id", "exact", "6"))

    @parameterized.expand(
        [
            # The create asks for realtime, and a team the pipeline does not process cannot turn it on.
            ("team_off_the_pipeline", None, False, "off"),
            # A load-test team runs the pipeline, but its users must not turn realtime on.
            ("team_granted_processing", RealtimeCohortLevel.PROCESSING, False, "processing"),
            ("team_serving", RealtimeCohortLevel.SERVING, True, "serving"),
        ]
    )
    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cohort_created_reports_realtime_classification(
        self,
        _name: str,
        access_level: RealtimeCohortLevel | None,
        expected_enabled: bool,
        expected_level: str,
        patch_calculate_cohort,
        patch_capture,
        patch_on_commit,
    ):
        if access_level is not None:
            RealtimeCohortTeamAccess.objects.create(
                team=self.team, level=access_level, purpose=RealtimeCohortAccessPurpose.LOAD_TEST
            )
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "performed an action",
                "realtime_enabled": True,
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "$pageview",
                                        "type": "behavioral",
                                        "value": "performed_event",
                                        "event_type": "events",
                                        "time_value": 30,
                                        "time_interval": "day",
                                    }
                                ],
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        cohort = Cohort.objects.get(id=response.json()["id"])
        reported = patch_capture.call_args[0][2]
        self.assertEqual(reported["cohort_type"], cohort.cohort_type)
        self.assertEqual(reported["cohort_type"], CohortType.REALTIME)
        self.assertFalse(reported["is_static"])
        self.assertEqual(
            reported["condition_type"],
            {"person_properties": False, "behavioral": True, "lifecycle": False, "cohorts": False},
        )
        self.assertEqual((reported["realtime_enabled"], reported["realtime_level"]), (expected_enabled, expected_level))

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_ch.delay",
        side_effect=calculate_cohort_ch,
    )
    @patch("products.cohorts.backend.models.util.sync_execute", side_effect=sync_execute)
    def test_action_persons_on_events(self, patch_sync_execute, patch_calculate_cohort, patch_capture, patch_on_commit):
        materialize("person", "favorite_number", table_column="properties")
        self.team.modifiers = {"personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS}
        self.team.save()
        _create_person(
            team=self.team,
            distinct_ids=[f"person_1"],
            properties={"favorite_number": 5},
        )
        _create_person(
            team=self.team,
            distinct_ids=[f"person_2"],
            properties={"favorite_number": 6},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="person_1",
            timestamp=datetime.now() - timedelta(hours=12),
        )
        action = create_action(
            team=self.team,
            steps_json=[
                {
                    "event": "$pageview",
                    "properties": [{"key": "favorite_number", "type": "person", "value": "5"}],
                }
            ],
        )

        # Make sure the endpoint works with and without the trailing slash
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "whatever",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": action.id,
                                        "type": "behavioral",
                                        "value": "performed_event",
                                        "negation": False,
                                        "event_type": "actions",
                                        "time_value": 30,
                                        "time_interval": "day",
                                        "explicit_datetime": "-30d",
                                    }
                                ],
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["created_by"]["id"], self.user.pk)
        self.assertEqual(patch_calculate_cohort.call_count, 1)
        self.assertEqual(patch_capture.call_count, 1)

        with self.capture_queries_startswith("INSERT INTO cohortpeople") as insert_statements:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{response.json()['id']}",
                data={
                    "name": "whatever2",
                    "description": "A great cohort!",
                    "groups": [{"properties": {"favorite_number": 6}}],
                    "created_by": "something something",
                    "last_calculation": "some random date",
                    "errors_calculating": 100,
                    "deleted": False,
                },
            )

            # Assert that the cohort calculation uses the materialized column
            # on the person table.
            self.assertIn(f"person.pmat_favorite_number", insert_statements[0])

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_list_cohorts_is_not_nplus1(self, patch_calculate_cohort, patch_capture):
        self.team.app_urls = ["http://somewebsite.com"]
        self.team.save()
        create_person(team=self.team, properties={"team_id": 5})
        create_person(team=self.team, properties={"team_id": 6})

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": [{"properties": {"team_id": 5}}]},
        )
        self.assertEqual(response.status_code, 201, response.content)

        with self.assertNumQueries(8):
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts")
            assert len(response.json()["results"]) == 1

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": [{"properties": {"team_id": 5}}]},
        )
        self.assertEqual(response.status_code, 201, response.content)
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": [{"properties": {"team_id": 5}}]},
        )
        self.assertEqual(response.status_code, 201, response.content)

        with self.assertNumQueries(8):
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts")
            assert len(response.json()["results"]) == 3

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_list_cohorts_does_not_join_team(self, patch_calculate_cohort, patch_capture):
        # The list serializer never reads `cohort.team`, and project scoping filters on the team ID,
        # so the cohort SELECT must not JOIN `posthog_team`. A JOIN hydrates the heavy team payload,
        # or, through a `team__project_id` filter, stops `cohort_team_created_idx` from serving the
        # ordered page. The query count does not change in either case, so assert the SQL directly.
        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": [{"properties": {"team_id": 5}}]},
        )

        with capture_db_queries() as context:
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts")
        assert response.status_code == status.HTTP_200_OK

        cohort_queries = [q["sql"] for q in context.captured_queries if 'FROM "posthog_cohort"' in q["sql"]]
        assert cohort_queries, "expected the list to run a query against posthog_cohort"
        for sql in cohort_queries:
            assert 'JOIN "posthog_team"' not in sql

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_list_cohorts_excludes_other_projects(self, patch_calculate_cohort, patch_capture):
        other_project_team = Team.objects.create(organization=self.organization)
        own = Cohort.objects.create(team=self.team, name="own")
        Cohort.objects.create(team=other_project_team, name="other project")

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts")

        assert response.status_code == status.HTTP_200_OK
        assert {c["id"] for c in response.json()["results"]} == {own.id}

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_detail_cohort_defers_deprecated_team_columns(self, patch_calculate_cohort, patch_capture):
        # Detail and write actions read `cohort.team`, so they keep the hydrating `select_related("team")`
        # JOIN. They must re-apply `.defer(*DEPRECATED_ATTRS)` the way `TeamManager` does on lazy loads, or
        # every retrieve re-reads the deprecated taxonomy columns (`event_names` and siblings) that TOAST
        # out to megabytes per team. `test_list_cohorts_does_not_join_team` guards only the list query,
        # so it cannot catch a dropped defer here. Assert the SQL directly.
        cohort_id = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": [{"properties": {"team_id": 5}}]},
        ).json()["id"]

        with capture_db_queries() as context:
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}")
        assert response.status_code == status.HTTP_200_OK

        # The query that hydrates the team carries a non-deprecated team column; find it to make sure the
        # detail path still JOINs and hydrates the team, so the deprecated-column check below is not vacuous.
        team_hydrating_queries = [
            q["sql"]
            for q in context.captured_queries
            if 'FROM "posthog_cohort"' in q["sql"] and 'posthog_team"."test_account_filters"' in q["sql"]
        ]
        assert team_hydrating_queries, "expected the detail fetch to hydrate the team onto the cohort row"
        # `event_names` is a deprecated taxonomy column that TOASTs out to megabytes. The defer keeps it off
        # the hydrated team row; dropping the defer would pull it back in.
        for sql in team_hydrating_queries:
            assert 'posthog_team"."event_names"' not in sql

    @parameterized.expand(
        [
            # A group with none of properties/action_id/event_id used to raise an uncaught
            # ValueError from Group.__init__ and surface as a 500.
            ("missing_all_keys", [{"days": 5}], "properties or action_id or event_id"),
            # A falsy-but-non-list value used to slip past validation and get persisted as-is.
            ("empty_string", "", "must be a list"),
            ("non_dict_entry", ["not-a-dict"], "must be an object"),
        ]
    )
    def test_creating_cohort_with_malformed_groups_returns_400(self, _name, groups, expected_detail):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": groups},
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn(expected_detail, response.json()["detail"])

    def test_create_cohort_with_legacy_groups_derives_filters_and_condition_type(self):
        groups = [
            {
                "properties": [
                    {
                        "key": "email",
                        "type": "person",
                        "value": "is_set",
                        "operator": "is_set",
                    }
                ]
            }
        ]
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Legacy group cohort", "groups": groups},
        )
        self.assertEqual(response.status_code, 201, response.content)
        cohort = Cohort.objects.get(pk=response.json()["id"])
        assert cohort.filters is not None
        leaf = cohort.filters["properties"]["values"][0]["values"][0]
        self.assertEqual((leaf["key"], leaf["type"], leaf["operator"]), ("email", "person", "is_set"))
        self.assertEqual(
            cohort.condition_type,
            {
                "person_properties": True,
                "behavioral": False,
                "lifecycle": False,
                "cohorts": False,
            },
        )

    def test_patch_cohort_with_legacy_groups_updates_derived_filters(self):
        initial_groups = [
            {
                "properties": [
                    {
                        "key": "email",
                        "type": "person",
                        "value": "is_set",
                        "operator": "is_set",
                    }
                ]
            }
        ]
        create_res = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Legacy cohort to patch", "groups": initial_groups},
        )
        self.assertEqual(create_res.status_code, 201)
        cohort_id = create_res.json()["id"]

        updated_groups = [
            {
                "properties": [
                    {
                        "key": "name",
                        "type": "person",
                        "value": "Alice",
                        "operator": "exact",
                    }
                ]
            }
        ]
        patch_res = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"groups": updated_groups},
        )
        self.assertEqual(patch_res.status_code, 200, patch_res.content)
        cohort = Cohort.objects.get(pk=cohort_id)
        assert cohort.filters is not None
        leaf = cohort.filters["properties"]["values"][0]["values"][0]
        self.assertEqual(
            (leaf["key"], leaf["type"], leaf["operator"], leaf["value"]), ("name", "person", "exact", "Alice")
        )

    @parameterized.expand(
        [
            # Passes validate_groups, but the behavioral leaf has no time window, so conversion fails.
            (
                "unconvertible_behavioral",
                {"event_type": "events", "key": "$pageview", "value": "performed_event", "type": "behavioral"},
                "could not be converted",
            ),
            # Converts, but the filters schema rejects it, as it does when sent as `filters`.
            ("hogql_leaf", {"type": "hogql", "key": "1 = 1"}, None),
        ]
    )
    def test_create_cohort_with_invalid_legacy_groups_returns_400(
        self, _name: str, leaf: dict, expected_detail: str | None
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Malformed legacy group cohort", "groups": [{"properties": [leaf]}]},
        )
        self.assertEqual(response.status_code, 400, response.content)
        if expected_detail:
            self.assertIn(expected_detail, response.json()["detail"])
        self.assertFalse(Cohort.objects.filter(team=self.team, name="Malformed legacy group cohort").exists())

    def test_patch_cohort_used_in_flag_rejects_behavioral_groups(self):
        def cohort_filter(cohort_id: int) -> dict[str, Any]:
            return {"key": "id", "value": cohort_id, "type": "cohort"}

        person_filters = {
            "properties": {
                "type": "AND",
                "values": [{"key": "email", "value": "is_set", "operator": "is_set", "type": "person"}],
            }
        }
        cohort = Cohort.objects.create(
            team=self.team,
            name="cohort in flag",
            filters=person_filters,
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [cohort_filter(cohort.pk)]}]},
            name="Cohort-based flag",
            key="cohort-flag",
            created_by=self.user,
        )

        behavioral_groups = [{"event_id": "$pageview", "days": 7}]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={"groups": behavioral_groups},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(response.json()["code"], "behavioral_cohort_found")
        self.assertIn("used in 1 active feature flag(s): Cohort-based flag.", response.json()["detail"])

    def test_static_cohort_csv_upload_end_to_end(self):
        """Test CSV upload end-to-end with actual celery task execution"""
        self.team.app_urls = ["http://somewebsite.com"]
        self.team.save()
        create_person(team=self.team, properties={"email": "email@example.org"})
        create_person(team=self.team, distinct_ids=["123"])
        create_person(team=self.team, distinct_ids=["456"])
        create_person(team=self.team, distinct_ids=["0"])  # Test edge case: '0' as distinct_id

        csv = SimpleUploadedFile(
            "example.csv",
            str.encode(
                """
User ID
email@example.org
123
0
"""
            ),
            content_type="application/csv",
        )

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts/",
                {"name": "test", "csv": csv, "is_static": True},
                format="multipart",
            )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])
        self.assertFalse(cohort.is_calculating)
        # Verify CSV parsing worked correctly - should include 123 and 0 (only existing distinct_ids)
        distinct_ids = _cohort_member_distinct_ids(cohort.team_id, cohort)
        self.assertEqual(distinct_ids, {"123", "0"})

        killed_attempt = CohortCalculationHistory.objects.create(
            team=self.team, cohort=cohort, filters={}, started_at=timezone.now() - timedelta(hours=1)
        )

        # Test CSV update
        csv_update = SimpleUploadedFile(
            "example.csv",
            str.encode(
                """
User ID
456
"""
            ),
            content_type="application/csv",
        )

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort.id}",
                {"name": "test", "csv": csv_update},
                format="multipart",
            )

        self.assertEqual(response.status_code, 200)
        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        # Verify CSV update worked - 456 should now be included
        distinct_ids = _cohort_member_distinct_ids(cohort.team_id, cohort)
        self.assertIn("456", distinct_ids)  # New ID should be included
        killed_attempt.refresh_from_db()
        self.assertIsNotNone(killed_attempt.finished_at)
        self.assertEqual(killed_attempt.error_code, CohortErrorCode.INTERRUPTED)

        # Test name-only update without CSV
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}",
            {"name": "test2"},
            format="multipart",
        )

        self.assertEqual(response.status_code, 200)
        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.name, "test2")
        # Verify distinct_ids remain the same after name-only update
        distinct_ids = _cohort_member_distinct_ids(cohort.team_id, cohort)
        self.assertIn("456", distinct_ids)  # Should still contain 456

    def test_static_cohort_create_and_patch_with_query(self):
        _create_person(
            distinct_ids=["123"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p2",
            timestamp=datetime.now() - timedelta(hours=12),
        )

        flush_persons_and_events()

        csv = SimpleUploadedFile(
            "example.csv",
            str.encode(
                """
User ID
email@example.org
123
0
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={
                "query": {
                    "kind": "ActorsQuery",
                    "properties": [
                        {
                            "key": "$some_prop",
                            "value": "something",
                            "type": "person",
                            "operator": PropertyOperator.EXACT,
                        }
                    ],
                }
            },
        )
        self.assertEqual(response.status_code, 200)
        cohort.refresh_from_db()

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    @patch("posthog.tasks.calculate_cohort.insert_cohort_from_query.delay")
    def test_static_cohort_patch_with_query_rejected_while_population_in_flight(
        self, mock_delay: MagicMock, mock_csv_delay: MagicMock
    ):
        query = {"kind": "ActorsQuery", "properties": []}
        cohort = Cohort.objects.create(team=self.team, name="static", is_static=True, query=query)
        url = f"/api/projects/{self.team.id}/cohorts/{cohort.pk}"
        stale_for_rename = Cohort.objects.get(pk=cohort.pk)
        stale_for_query = Cohort.objects.get(pk=cohort.pk)
        stale_for_csv = Cohort.objects.get(pk=cohort.pk)
        csv = SimpleUploadedFile("example.csv", b"distinct_id\n123\n", content_type="application/csv")

        first = self.client.patch(url, data={"query": query})
        cohort.refresh_from_db()
        claimed_at = cohort.population_claimed_at
        self.assertIsNotNone(claimed_at)
        marker = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        Cohort.objects.filter(pk=cohort.pk).update(population_marker=marker)
        with patch.object(CohortViewSet, "get_object", return_value=stale_for_rename):
            rename = self.client.patch(url, data={"name": "renamed"})
        with patch.object(CohortViewSet, "get_object", return_value=stale_for_query):
            second = self.client.patch(url, data={"query": query})
        with patch.object(CohortViewSet, "get_object", return_value=stale_for_csv):
            csv_upload = self.client.patch(url, data={"csv": csv}, format="multipart")

        self.assertEqual(first.status_code, 200, first.json())
        self.assertEqual(rename.status_code, 200, rename.json())
        self.assertEqual(second.status_code, 400, second.json())
        self.assertEqual(second.json()["attr"], "query")
        self.assertEqual(csv_upload.status_code, 400, csv_upload.json())
        self.assertEqual(
            (csv_upload.json()["attr"], csv_upload.json()["detail"]),
            ("csv", "This cohort is still being populated. Try again when it finishes."),
        )
        mock_delay.assert_called_once_with(cohort.pk, self.team.id)
        mock_csv_delay.assert_not_called()
        cohort.refresh_from_db()
        self.assertEqual(
            (cohort.name, cohort.pending_population_mode, cohort.population_marker, cohort.population_claimed_at),
            ("renamed", CohortPopulationMode.APPEND, marker, claimed_at),
        )

    def test_static_cohort_rename_from_stale_read_keeps_recalculation_fields(self) -> None:
        cohort = Cohort.objects.create(team=self.team, name="static", is_static=True, count=0, errors_calculating=0)
        stale_for_rename = Cohort.objects.get(pk=cohort.pk)
        finished_at = datetime(2026, 11, 7, 12, 30, tzinfo=UTC)
        Cohort.objects.filter(pk=cohort.pk).update(count=42, last_calculation=finished_at, errors_calculating=1)

        with patch.object(CohortViewSet, "get_object", return_value=stale_for_rename):
            response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort.pk}", data={"name": "renamed"})

        self.assertEqual(response.status_code, 200, response.json())
        cohort.refresh_from_db()
        self.assertEqual(
            (cohort.name, cohort.count, cohort.last_calculation, cohort.errors_calculating),
            ("renamed", 42, finished_at, 1),
        )

    @parameterized.expand(
        [
            (
                "query",
                "posthog.tasks.calculate_cohort.insert_cohort_from_query.delay",
                lambda: {"data": {"query": {"kind": "ActorsQuery", "properties": []}}},
            ),
            (
                "csv",
                "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
                lambda: {
                    "data": {
                        "csv": SimpleUploadedFile("example.csv", b"distinct_id\n123\n", content_type="application/csv")
                    },
                    "format": "multipart",
                },
            ),
        ]
    )
    def test_static_cohort_patch_releases_claim_when_enqueue_fails(
        self, source_field: str, delay_path: str, request_kwargs: Callable[[], dict[str, Any]]
    ):
        # The run fields a replace the sweep gave up on leaves behind, while its worker may still be running.
        old_marker = timezone.now().replace(microsecond=0) - timedelta(hours=1)
        cohort = Cohort.objects.create(
            team=self.team,
            name="static",
            is_static=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
            population_marker=old_marker,
            population_copy_started=True,
            population_first_marker=old_marker,
        )
        url = f"/api/projects/{self.team.id}/cohorts/{cohort.pk}"

        with patch(delay_path, side_effect=[ConnectionError("broker down"), None]) as mock_delay:
            failed = self.client.patch(url, **request_kwargs())
            cohort.refresh_from_db()
            self.assertFalse(cohort.is_calculating)
            self.assertIsNone(cohort.pending_population_mode)
            self.assertIsNone(cohort.population_marker)
            self.assertIsNone(cohort.population_claimed_at)
            self.assertFalse(cohort.population_copy_started)
            self.assertIsNone(cohort.population_first_marker)
            # Also seed stale copy_started/first_marker before the succeeding claim to confirm a fresh claim resets both.
            Cohort.objects.filter(pk=cohort.pk).update(population_copy_started=True, population_first_marker=old_marker)
            retried = self.client.patch(url, **request_kwargs())

        self.assertEqual(failed.status_code, 400, failed.json())
        self.assertEqual(failed.json()["attr"], source_field)
        self.assertEqual(retried.status_code, 200, retried.json())
        self.assertEqual(mock_delay.call_count, 2)
        cohort.refresh_from_db()
        # Either way the stale replace is gone. A CSV import records no mode, because its task never clears one. The
        # marker, copy flag and first marker are gone too, so the old worker fails its next marker check and the new
        # run never inherits copy state from a killed run.
        self.assertEqual(
            (
                cohort.pending_population_mode,
                cohort.population_marker,
                cohort.population_copy_started,
                cohort.population_first_marker,
            ),
            (CohortPopulationMode.APPEND if source_field == "query" else None, None, False, None),
        )

    def test_static_cohort_patch_population_mode_replace_rejected_when_flag_off(self) -> None:
        cohort = Cohort.objects.create(team=self.team, name="static", is_static=True)
        url = f"/api/projects/{self.team.id}/cohorts/{cohort.pk}"

        with patch("posthog.api.cohort.is_static_cohort_replace_enabled", return_value=False):
            response = self.client.patch(
                url,
                data={
                    "query": {"kind": "HogQLQuery", "query": "select 1"},
                    "population_mode": "replace",
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "population_mode")
        self.assertIn("The static cohort replace option is not enabled.", response.json()["detail"])

    def test_static_cohort_patch_population_mode_replace_wires_claim_and_task(self) -> None:
        cohort = Cohort.objects.create(team=self.team, name="static", is_static=True)
        url = f"/api/projects/{self.team.id}/cohorts/{cohort.pk}"
        claimed_at = datetime(2026, 11, 7, 12, 0, 10, tzinfo=UTC)

        with (
            time_machine.travel(claimed_at, tick=False),
            patch("posthog.api.cohort.is_static_cohort_replace_enabled", return_value=True),
            patch("posthog.tasks.calculate_cohort.insert_cohort_from_query.delay") as mock_delay,
        ):
            response = self.client.patch(
                url,
                data={
                    "query": {"kind": "HogQLQuery", "query": "select 1"},
                    "population_mode": "replace",
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        cohort.refresh_from_db()
        self.assertTrue(cohort.is_calculating)
        self.assertEqual(cohort.pending_population_mode, CohortPopulationMode.REPLACE)
        self.assertIsNone(cohort.population_marker)
        self.assertEqual(cohort.population_claimed_at, claimed_at)
        mock_delay.assert_called_once_with(cohort.pk, self.team.id)

    @parameterized.expand(
        [
            ("metadata", lambda: {"name": "renamed"}, False),
            ("claim", lambda: {"name": "claimed", "query": {"kind": "HogQLQuery", "query": "select 1"}}, True),
            (
                "static_to_dynamic",
                lambda: {
                    "is_static": False,
                    "filters": {
                        "properties": {
                            "type": "OR",
                            "values": [
                                {
                                    "type": "AND",
                                    "values": [
                                        {
                                            "key": "email",
                                            "type": "person",
                                            "value": ["user@example.com"],
                                            "operator": "exact",
                                        }
                                    ],
                                }
                            ],
                        }
                    },
                },
                True,
            ),
        ]
    )
    def test_stale_cohort_instance_patch_preserves_last_replace_fields(
        self, _name: str, payload_fn: Callable[[], dict[str, Any]], expects_calculating: bool
    ) -> None:
        cohort = Cohort.objects.create(team=self.team, name="static", is_static=True)
        stale_instance = Cohort.objects.get(pk=cohort.pk)
        finished_marker = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        finished_floor = finished_marker - timedelta(seconds=5)
        Cohort.objects.filter(pk=cohort.pk).update(
            last_replace_marker=finished_marker,
            last_replace_floor=finished_floor,
        )

        with (
            patch.object(CohortViewSet, "get_object", return_value=stale_instance),
            patch("posthog.tasks.calculate_cohort.insert_cohort_from_query.delay"),
            patch.object(Cohort, "enqueue_calculation"),
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
                data=payload_fn(),
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.json())
        cohort.refresh_from_db()
        self.assertEqual(cohort.last_replace_marker, finished_marker)
        self.assertEqual(cohort.last_replace_floor, finished_floor)
        self.assertEqual(cohort.is_calculating, expects_calculating)

    def test_dynamic_cohort_patch_still_writes_is_calculating(self) -> None:
        cohort = Cohort.objects.create(
            team=self.team,
            name="dynamic",
            is_static=False,
            is_calculating=False,
            groups=[{"properties": [{"key": "email", "value": "user@example.com", "type": "person"}]}],
        )

        with patch.object(Cohort, "enqueue_calculation"):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
                data={"name": "dynamic renamed"},
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.json())
        cohort.refresh_from_db()
        self.assertTrue(cohort.is_calculating)

    def test_switching_cohort_to_dynamic_mid_replace_stops_replace_finalization(self) -> None:
        from posthog.tasks.calculate_cohort import insert_cohort_from_query

        from products.cohorts.backend.models.util import insert_cohort_people_into_pg

        run = uuid4().hex[:8]
        create_person(team=self.team, distinct_ids=[f"{run}-dyn"], properties={"tag": f"{run}-in"}, uuid=uuid4())
        flush_persons_and_events()
        cohort = Cohort.objects.create(
            team=self.team,
            name="static-turning-dynamic",
            is_static=True,
            count=7,
            query={"kind": "HogQLQuery", "query": f"SELECT id FROM persons WHERE properties.tag = '{run}-in'"},
        )
        claimed_at = timezone.now().replace(microsecond=0)
        Cohort.objects.filter(pk=cohort.pk).update(
            is_calculating=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
            population_claimed_at=claimed_at,
        )

        def flip_to_dynamic_then_copy(*args: Any, **kwargs: Any) -> None:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
                data={
                    "is_static": False,
                    "filters": {
                        "properties": {
                            "type": "OR",
                            "values": [
                                {
                                    "type": "AND",
                                    "values": [
                                        {
                                            "key": "email",
                                            "type": "person",
                                            "value": ["user@example.com"],
                                            "operator": "exact",
                                        }
                                    ],
                                }
                            ],
                        }
                    },
                },
                format="json",
            )
            self.assertEqual(response.status_code, 200, response.json())
            insert_cohort_people_into_pg(*args, **kwargs)

        with (
            patch("posthog.tasks.calculate_cohort.is_static_cohort_replace_enabled", return_value=True),
            patch.object(Cohort, "enqueue_calculation"),
            patch(
                "products.cohorts.backend.models.util.insert_cohort_people_into_pg",
                side_effect=flip_to_dynamic_then_copy,
            ),
        ):
            insert_cohort_from_query(cohort.pk, self.team.pk)

        cohort.refresh_from_db()
        self.assertFalse(cohort.is_static)
        self.assertTrue(cohort.is_calculating)
        self.assertEqual(cohort.count, 7)
        self.assertIsNone(cohort.pending_population_mode)
        self.assertIsNone(cohort.population_marker)
        self.assertIsNone(cohort.population_claimed_at)
        self.assertEqual(list_cohort_member_ids(self.team.pk, cohort.pk), [])
        # Adds and appends skip _offset = 1 rows until a replace finishes, so they ignore these if the cohort is
        # populated statically again.

    def test_calculation_history_endpoint_and_serializer_expose_mode(self) -> None:
        cohort = Cohort.objects.create(team=self.team, name="Static with History", is_static=True)
        history = CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now() - timedelta(minutes=5),
            finished_at=timezone.now(),
            count=42,
            mode=CohortPopulationMode.REPLACE,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/calculation_history/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], str(history.id))
        self.assertEqual(results[0]["mode"], "replace")

        # Read-only check: mode passed to serializer is not accepted in validated_data
        serializer = CohortCalculationHistorySerializer(
            data={"mode": "append", "cohort": cohort.id, "team": self.team.id, "filters": {}}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("mode", serializer.validated_data)

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_csv_patch_recovers_csv_only_cohort_left_calculating(self, mock_csv_delay: MagicMock):
        cohort = Cohort.objects.create(team=self.team, name="static", is_static=True, is_calculating=True)
        csv = SimpleUploadedFile("example.csv", b"distinct_id\n123\n", content_type="application/csv")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}", data={"csv": csv}, format="multipart"
        )

        self.assertEqual(response.status_code, 200, response.json())
        mock_csv_delay.assert_called_once()

    @patch(
        "posthog.tasks.calculate_cohort.insert_cohort_from_filters.delay",
        side_effect=insert_cohort_from_filters,
    )
    def test_static_cohort_create_with_criteria(self, _insert_cohort_from_filters: MagicMock):
        matching_person = _create_person(
            distinct_ids=["criteria-match"],
            team_id=self.team.pk,
            properties={"email": "match@example.com"},
        )
        _create_person(
            distinct_ids=["criteria-miss"],
            team_id=self.team.pk,
            properties={"email": "miss@example.com"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "criteria snapshot",
                "is_static": True,
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "match@example.com",
                                        "operator": PropertyOperator.EXACT,
                                    }
                                ],
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])
        self.assertTrue(cohort.is_static)
        self.assertEqual(cohort.count, 1)

        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 1)
        self.assertEqual(_cohort_member_uuids(cohort.team_id, cohort), {str(matching_person.uuid)})

    @patch(
        "posthog.tasks.calculate_cohort.insert_cohort_from_filters.delay",
        side_effect=insert_cohort_from_filters,
    )
    def test_static_cohort_create_with_criteria_zero_matches(self, _insert_cohort_from_filters: MagicMock):
        _create_person(
            distinct_ids=["no-match"],
            team_id=self.team.pk,
            properties={"email": "nobody@example.com"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "empty criteria snapshot",
                "is_static": True,
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "nonexistent@example.com",
                                        "operator": PropertyOperator.EXACT,
                                    }
                                ],
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])
        self.assertTrue(cohort.is_static)
        self.assertEqual(cohort.count, 0)
        self.assertFalse(cohort.is_calculating)

        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 0)

    @patch(
        "posthog.tasks.calculate_cohort.insert_cohort_from_filters.delay",
        side_effect=insert_cohort_from_filters,
    )
    def test_static_cohort_create_with_behavioral_criteria(self, _insert_cohort_from_filters: MagicMock):
        performed = _create_person(distinct_ids=["did-pageview"], team_id=self.team.pk)
        _create_person(distinct_ids=["no-pageview"], team_id=self.team.pk)
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="did-pageview",
            timestamp=datetime.now() - timedelta(hours=12),
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "behavioral snapshot",
                "is_static": True,
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "$pageview",
                                        "type": "behavioral",
                                        "value": "performed_event",
                                        "event_type": "events",
                                        "time_value": 30,
                                        "time_interval": "day",
                                    }
                                ],
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])
        self.assertTrue(cohort.is_static)
        self.assertEqual(cohort.count, 1)

        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 1)
        self.assertEqual(_cohort_member_uuids(cohort.team_id, cohort), {str(performed.uuid)})

    @patch(
        "posthog.tasks.calculate_cohort.insert_cohort_from_filters.delay",
        side_effect=insert_cohort_from_filters,
    )
    def test_static_cohort_create_with_or_nested_criteria(self, _insert_cohort_from_filters: MagicMock):
        first_match = _create_person(
            distinct_ids=["or-match-1"],
            team_id=self.team.pk,
            properties={"email": "first@example.com"},
        )
        second_match = _create_person(
            distinct_ids=["or-match-2"],
            team_id=self.team.pk,
            properties={"email": "second@example.com"},
        )
        _create_person(
            distinct_ids=["or-miss"],
            team_id=self.team.pk,
            properties={"email": "other@example.com"},
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "or criteria snapshot",
                "is_static": True,
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "OR",
                                "values": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "first@example.com",
                                        "operator": PropertyOperator.EXACT,
                                    },
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "second@example.com",
                                        "operator": PropertyOperator.EXACT,
                                    },
                                ],
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])
        self.assertTrue(cohort.is_static)
        self.assertEqual(cohort.count, 2)

        self.assertEqual(_cohort_member_uuids(cohort.team_id, cohort), {str(first_match.uuid), str(second_match.uuid)})

    def test_static_cohort_rejects_criteria_edits_after_creation(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="criteria snapshot",
            is_static=True,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": "match@example.com",
                                    "operator": PropertyOperator.EXACT,
                                }
                            ],
                        }
                    ],
                }
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "other@example.com",
                                        "operator": PropertyOperator.EXACT,
                                    }
                                ],
                            }
                        ],
                    }
                }
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Editing the criteria of a static cohort is not supported yet", response.json()["detail"])

    def test_static_cohort_rejects_filter_wipe_after_creation(self):
        """Sending empty filters on a criteria-based static cohort must not wipe the stored criteria."""
        cohort = Cohort.objects.create(
            team=self.team,
            name="criteria snapshot",
            is_static=True,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": "match@example.com",
                                    "operator": PropertyOperator.EXACT,
                                }
                            ],
                        }
                    ],
                }
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={"filters": {"properties": {}}},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Editing the criteria of a static cohort is not supported yet", response.json()["detail"])

    def test_static_cohort_rejects_adding_criteria_to_csv_cohort(self):
        """Adding filter criteria to a CSV-uploaded static cohort must be rejected
        so that filters don't get silently saved without being acted on."""
        cohort = Cohort.objects.create(
            team=self.team,
            name="csv upload cohort",
            is_static=True,
            filters={"properties": {}},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "match@example.com",
                                        "operator": PropertyOperator.EXACT,
                                    }
                                ],
                            }
                        ],
                    }
                }
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Editing the criteria of a static cohort is not supported yet", response.json()["detail"])

    @parameterized.expand([("distinct-id",), ("distinct_id",)])
    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_with_distinct_id_column(
        self, distinct_id_column_header, patch_calculate_cohort_from_list
    ):
        """Test multi-column CSV upload with distinct_id column"""
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])
        person3 = create_person(team=self.team, distinct_ids=["0"])  # Test edge case: '0' as distinct_id

        csv = SimpleUploadedFile(
            "multicolumn.csv",
            str.encode(
                f"""name,{distinct_id_column_header},email
John Doe,user123,john@example.com
Jane Smith,user456,jane@example.com
Zero User,0,zero@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_multicolumn", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        # Verify all three persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 3)

        # Verify specific persons are in the cohort
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)
        self.assertIn(str(person3.uuid), person_uuids_in_cohort)

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_multicolumn_without_valid_identifier_fails(
        self, patch_calculate_cohort_from_list
    ):
        """Test that multi-column CSV without distinct_id column fails with clear error"""
        csv = SimpleUploadedFile(
            "no_distinct_id.csv",
            str.encode(
                """name,age
John Doe,30
Jane Smith,25
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_fail", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        response_data = response.json()
        self.assertEqual(response_data["attr"], "csv")
        self.assertIn("distinct_id", response_data["detail"])
        self.assertIn("'name', 'age'", response_data["detail"])
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 0)

    @parameterized.expand([("person-id",), ("person_id",), ("Person .id",), ("Person.id",)])
    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_with_person_uuid_column(
        self, person_id_column_header, patch_calculate_cohort_from_list
    ):
        """Test CSV upload with person_id column using async task"""
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        csv = SimpleUploadedFile(
            f"{person_id_column_header}.csv",
            str.encode(
                f"""name,{person_id_column_header},email
John Doe,{person1.uuid},john@example.com
Jane Smith,{person2.uuid},jane@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": f"test_{person_id_column_header}", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

        # Verify specific persons are in the cohort
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_multicolumn_with_bom_prefixed_header(self, patch_calculate_cohort_from_list):
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        csv = SimpleUploadedFile(
            "excel_export.csv",
            b"\xef\xbb\xbf"
            + f"""person_id,email
{person1.uuid},john@example.com
{person2.uuid},jane@example.com
""".encode(),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_bom_multicolumn", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_single_column_with_bom_prefixed_header(self, patch_calculate_cohort_from_list):
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        csv = SimpleUploadedFile(
            "excel_single_column.csv",
            b"\xef\xbb\xbf"
            + f"""person_id
{person1.uuid}
{person2.uuid}
""".encode(),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_bom_single_column", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        self.assertEqual(patch_calculate_cohort_from_list.call_args.kwargs["id_type"], "person_id")
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_person_id_preference_over_email(self, patch_calculate_cohort_from_list):
        """Test that person_id is preferred over email when both columns are present"""
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        # Create persons with emails that would match if email was used instead
        person_with_email1 = create_person(
            team=self.team,
            distinct_ids=["email_user1"],
            properties={"email": "john@example.com"},
        )
        person_with_email2 = create_person(
            team=self.team,
            distinct_ids=["email_user2"],
            properties={"email": "jane@example.com"},
        )

        csv = SimpleUploadedFile(
            "person_id_and_email.csv",
            str.encode(
                f"""name,person_id,email
John Doe,{person1.uuid},john@example.com
Jane Smith,{person2.uuid},jane@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_person_id_over_email", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

        # Verify specific persons are in the cohort (the ones matched by person_id, not email)
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

        # Verify that persons matched by email are NOT in the cohort
        self.assertNotIn(str(person_with_email1.uuid), person_uuids_in_cohort)
        self.assertNotIn(str(person_with_email2.uuid), person_uuids_in_cohort)

    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_distinct_id_preference_over_email(self, patch_calculate_cohort_from_list):
        """Test that distinct_id is preferred over email when both columns are present"""
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        # Create persons with emails that would match if email was used instead
        person_with_email1 = create_person(
            team=self.team,
            distinct_ids=["email_user1"],
            properties={"email": "john@example.com"},
        )
        person_with_email2 = create_person(
            team=self.team,
            distinct_ids=["email_user2"],
            properties={"email": "jane@example.com"},
        )

        csv = SimpleUploadedFile(
            "distinct_id_and_email.csv",
            str.encode(
                """name,distinct_id,email
John Doe,user123,john@example.com
Jane Smith,user456,jane@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_distinct_id_over_email", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

        # Verify specific persons are in the cohort (the ones matched by distinct_id, not email)
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

        # Verify that persons matched by email are NOT in the cohort
        self.assertNotIn(str(person_with_email1.uuid), person_uuids_in_cohort)
        self.assertNotIn(str(person_with_email2.uuid), person_uuids_in_cohort)

    def test_static_cohort_with_manually_added_person_ids(self):
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": f"test_upload_with_person_ids",
                "_create_static_person_ids": [person1.uuid, person2.uuid],
                "is_static": True,
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)

        response_data = response.json()
        cohort = Cohort.objects.get(pk=response_data["id"])

        # Verify the response contains a valid count (not a CombinedExpression or None)
        self.assertIn("count", response_data)
        self.assertIsInstance(response_data["count"], int)
        self.assertEqual(response_data["count"], 2)

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

        # Verify specific persons are in the cohort
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

    def test_static_cohort_with_too_many_manually_added_person_ids(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "test_too_many_person_ids",
                "_create_static_person_ids": [str(uuid4()) for _ in range(DEFAULT_COHORT_INSERT_BATCH_SIZE + 1)],
                "is_static": True,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["attr"], "_create_static_person_ids")
        self.assertFalse(Cohort.objects.filter(team=self.team, name="test_too_many_person_ids").exists())

    def test_static_cohort_csv_and_manually_added(self):
        """Test CSV upload with person_id column using async task"""
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        csv = SimpleUploadedFile(
            f"{person1}.csv",
            str.encode(
                f"""name,person_id,email
John Doe,{person1.uuid},john@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": f"test_csv_and_manual",
                "csv": csv,
                "_create_static_person_ids": [person2.uuid],
                "is_static": True,
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

        # Verify specific persons are in the cohort
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_person_id_preference_over_distinct_id(self, patch_calculate_cohort_from_list):
        """Test that person_id is preferred over distinct_id when both columns are present"""
        person1 = create_person(team=self.team, distinct_ids=["distinct123"])
        person2 = create_person(team=self.team, distinct_ids=["distinct456"])

        csv = SimpleUploadedFile(
            "both_columns.csv",
            str.encode(
                f"""name,person_id,distinct_id,email
John Doe,{person1.uuid},ignore_this_distinct_id,john@example.com
Jane Smith,{person2.uuid},ignore_this_too,jane@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_preference", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        # Should use person_id task, not distinct_id task
        patch_calculate_cohort_from_list.assert_called_once_with(
            response.json()["id"],
            [str(person1.uuid), str(person2.uuid)],
            team_id=self.team.id,
            id_type="person_id",
            email_property_key=None,
        )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_with_empty_person_ids(self, patch_calculate_cohort_from_list):
        """Test CSV with person_id column but some empty values"""
        person1 = create_person(team=self.team, distinct_ids=["user123"])

        csv = SimpleUploadedFile(
            "empty_person_ids.csv",
            str.encode(
                f"""name,person_id,email
John Doe,{person1.uuid},john@example.com
Empty Person,,empty@example.com
Jane Smith,   ,jane@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_empty_person_ids", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        # Should only include the non-empty person_id
        patch_calculate_cohort_from_list.assert_called_once_with(
            response.json()["id"],
            [str(person1.uuid)],
            team_id=self.team.id,
            id_type="person_id",
            email_property_key=None,
        )

    def test_static_cohort_csv_upload_multicolumn_without_any_id_fails(self):
        """Test that multi-column CSV without person_id or distinct_id column fails with updated error message"""
        csv = SimpleUploadedFile(
            "no_id_columns.csv",
            str.encode(
                """name,age
John Doe,30
Jane Smith,25
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_fail", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        response_data = response.json()
        self.assertEqual(response_data["attr"], "csv")
        # Should reference all supported ID column types with clearer messaging
        self.assertIn("at least one column with a supported ID header", response_data["detail"])
        self.assertIn("person_id", response_data["detail"])
        self.assertIn("distinct_id", response_data["detail"])
        self.assertIn("'name', 'age'", response_data["detail"])

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_empty_file_fails(self, patch_calculate_cohort_from_list):
        """Test that empty CSV file fails with clear error"""
        csv = SimpleUploadedFile(
            "empty.csv",
            str.encode(""),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_empty", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        response_data = response.json()
        self.assertEqual(response_data["attr"], "csv")
        self.assertIn("empty", response_data["detail"])
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 0)

    @parameterized.expand([("create",), ("update",)])
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_rejects_file_over_size_limit(self, action, patch_calculate_cohort_from_list):
        csv = SimpleUploadedFile("ids.csv", b"user_1\nuser_2\n", content_type="application/csv")

        with override_settings(COHORT_CSV_UPLOAD_MAX_BYTES=4):
            if action == "create":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/cohorts/",
                    {"name": "test_size", "csv": csv, "is_static": True},
                    format="multipart",
                )
                self.assertFalse(Cohort.objects.filter(team=self.team, name="test_size").exists())
            else:
                cohort = Cohort.objects.create(team=self.team, name="before", is_static=True)
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/cohorts/{cohort.id}",
                    {"name": "after", "csv": csv},
                    format="multipart",
                )
                cohort.refresh_from_db()
                self.assertEqual(cohort.name, "before")
                self.assertFalse(cohort.is_calculating)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["attr"], "csv")
        self.assertIn("larger than the limit of 4 bytes", response.json()["detail"])
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 0)

    @parameterized.expand(
        [
            ("single_column_over_limit", b"user_1\nuser_2\nuser_3\n", 400),
            ("multi_column_over_limit", b"name,distinct_id\na,user_1\nb,user_2\nc,user_3\n", 400),
            ("single_column_at_limit", b"user_1\nuser_2\n", 201),
            ("multi_column_at_limit", b"name,distinct_id\na,user_1\nb,user_2\n", 201),
        ]
    )
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_row_limit(
        self, _name, content, expected_status, patch_calculate_cohort_from_list
    ):
        csv = SimpleUploadedFile("ids.csv", content, content_type="application/csv")

        with override_settings(COHORT_CSV_UPLOAD_MAX_ROWS=2):
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts/",
                {"name": "test_rows", "csv": csv, "is_static": True},
                format="multipart",
            )

        self.assertEqual(response.status_code, expected_status)
        if expected_status == 400:
            self.assertEqual(response.json()["attr"], "csv")
            self.assertIn("more than 2 rows", response.json()["detail"])
            self.assertFalse(Cohort.objects.filter(team=self.team, name="test_rows").exists())
            self.assertEqual(patch_calculate_cohort_from_list.call_count, 0)
        else:
            patch_calculate_cohort_from_list.assert_called_once_with(
                response.json()["id"],
                ["user_1", "user_2"],
                team_id=self.team.id,
                id_type="distinct_id",
                email_property_key=None,
            )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_rejects_invalid_utf8_after_first_chunk(self, patch_calculate_cohort_from_list):
        # The reader decodes in chunks of about 8 KB, so this byte fails inside the ID extraction loop.
        content = b"".join(f"user_{i}\n".encode() for i in range(3000)) + b"caf\xe9\n"
        csv = SimpleUploadedFile("ids.csv", content, content_type="application/csv")

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_encoding", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["attr"], "csv")
        self.assertIn("UTF-8", response.json()["detail"])
        self.assertFalse(Cohort.objects.filter(team=self.team, name="test_encoding").exists())
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 0)

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_reads_file_spooled_to_disk(self, patch_calculate_cohort_from_list):
        csv = SimpleUploadedFile(
            "ids.csv", "\ufeffemail\na@example.com\nb@example.com\n".encode(), content_type="application/csv"
        )

        # A file above FILE_UPLOAD_MAX_MEMORY_SIZE reaches the serializer as a TemporaryUploadedFile.
        with override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1):
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts/",
                {"name": "test_disk", "csv": csv, "is_static": True},
                format="multipart",
            )

        self.assertEqual(response.status_code, 201)
        patch_calculate_cohort_from_list.assert_called_once_with(
            response.json()["id"],
            ["a@example.com", "b@example.com"],
            team_id=self.team.id,
            id_type="email",
            email_property_key="email",
        )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_no_valid_ids_fails(self, patch_calculate_cohort_from_list):
        """Test that CSV with no valid distinct IDs fails with clear error"""
        csv = SimpleUploadedFile(
            "no_ids.csv",
            str.encode(
                """,,,
,
,
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_no_ids", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        response_data = response.json()
        self.assertEqual(response_data["attr"], "csv")
        self.assertIn(
            "no valid person IDs, distinct IDs, or email addresses",
            response_data["detail"],
        )
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 0)

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_single_column_backwards_compatibility(self, patch_calculate_cohort_from_list):
        """Test that single-column CSV still works (backwards compatibility)"""
        create_person(team=self.team, distinct_ids=["legacy_user"])

        csv = SimpleUploadedFile(
            "single_column.csv",
            str.encode(
                """legacy_user
another_user
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_legacy", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 1)
        patch_calculate_cohort_from_list.assert_called_with(
            response.json()["id"],
            ["legacy_user", "another_user"],
            team_id=self.team.id,
            id_type="distinct_id",
            email_property_key=None,
        )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_single_column_person_ids(self, patch_calculate_cohort_from_list):
        """Test that single-column CSV with person_id header is treated as person UUIDs"""
        person1 = create_person(team=self.team)
        person2 = create_person(team=self.team)

        csv = SimpleUploadedFile(
            "person_ids.csv",
            str.encode(
                f"""person_id
{person1.uuid}
{person2.uuid}
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_person_ids", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 1)
        # Single column format with person_id header uses person UUID processing
        patch_calculate_cohort_from_list.assert_called_with(
            response.json()["id"],
            [str(person1.uuid), str(person2.uuid)],
            team_id=self.team.id,
            id_type="person_id",
            email_property_key=None,
        )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_whitespace_handling(self, patch_calculate_cohort_from_list):
        """Test that whitespace is properly trimmed from distinct IDs in multi-column CSV"""
        create_person(team=self.team, distinct_ids=["user123"])
        create_person(team=self.team, distinct_ids=["user456"])

        csv = SimpleUploadedFile(
            "whitespace.csv",
            str.encode(
                """name,distinct_id,email
John Doe,  user123  ,john@example.com
Jane Smith,	user456	,jane@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_whitespace", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 1)
        # Verify whitespace is trimmed from distinct IDs
        patch_calculate_cohort_from_list.assert_called_with(
            response.json()["id"],
            ["user123", "user456"],
            team_id=self.team.id,
            id_type="distinct_id",
            email_property_key=None,
        )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_with_commas_in_distinct_ids(self, patch_calculate_cohort_from_list):
        """Test that CSV quoting/escaping works when distinct IDs contain commas"""
        create_person(team=self.team, distinct_ids=["user,123"])
        create_person(team=self.team, distinct_ids=["user,456,special"])

        csv = SimpleUploadedFile(
            "comma_ids.csv",
            str.encode(
                """name,distinct_id,email
"John Doe","user,123","john@example.com"
"Jane Smith","user,456,special","jane@example.com"
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_comma_ids", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 1)
        # Verify comma-containing distinct IDs are correctly parsed
        patch_calculate_cohort_from_list.assert_called_with(
            response.json()["id"],
            ["user,123", "user,456,special"],
            team_id=self.team.id,
            id_type="distinct_id",
            email_property_key=None,
        )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_with_quotes_in_distinct_ids(self, patch_calculate_cohort_from_list):
        """Test that CSV escaping works when distinct IDs contain quotes"""
        create_person(team=self.team, distinct_ids=['user"123'])
        create_person(team=self.team, distinct_ids=['user"special"456'])

        csv = SimpleUploadedFile(
            "quote_ids.csv",
            str.encode(
                """name,distinct_id,email
"John Doe","user""123","john@example.com"
"Jane Smith","user""special""456","jane@example.com"
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_quote_ids", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 1)
        # Verify quote-containing distinct IDs are correctly parsed
        patch_calculate_cohort_from_list.assert_called_with(
            response.json()["id"],
            ['user"123', 'user"special"456'],
            team_id=self.team.id,
            id_type="distinct_id",
            email_property_key=None,
        )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_upload_with_inconsistent_column_count(self, patch_calculate_cohort_from_list):
        """Test that rows with incorrect column count are gracefully skipped in multi-column CSV"""
        create_person(team=self.team, distinct_ids=["user123"])
        create_person(team=self.team, distinct_ids=["user456"])

        csv = SimpleUploadedFile(
            "inconsistent_columns.csv",
            str.encode(
                """email,distinct_id
myemail@posthog.com,user123
incomplete_row_missing_distinct_id
anotheremail@posthog.com,user456
another_incomplete_row
user789
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_inconsistent", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 1)
        # Verify only rows with correct column count are processed
        # Should skip: "incomplete_row_missing_distinct_id", "another_incomplete_row", "user789"
        # Should include: "user123", "user456"
        patch_calculate_cohort_from_list.assert_called_with(
            response.json()["id"],
            ["user123", "user456"],
            team_id=self.team.id,
            id_type="distinct_id",
            email_property_key=None,
        )

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    def test_static_cohort_csv_sets_is_calculating(self, patch_calculate_cohort_from_list):
        """Test that is_calculating is set to True immediately when CSV is uploaded"""
        create_person(team=self.team, distinct_ids=["user123"])

        csv = SimpleUploadedFile(
            "test.csv",
            str.encode(
                """distinct_id
user123
user456
"""
            ),
            content_type="application/csv",
        )

        # Create cohort with CSV upload
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_calculating", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort_id = response.json()["id"]

        # Check that is_calculating was set to True
        cohort = Cohort.objects.get(pk=cohort_id)
        self.assertTrue(
            cohort.is_calculating,
            "is_calculating should be True immediately after CSV upload",
        )

        # Verify the task was called
        patch_calculate_cohort_from_list.assert_called_once()

    def test_static_cohort_csv_resets_is_calculating_on_error(self):
        """Test that is_calculating is reset to False when CSV processing fails"""
        # Try to upload an invalid CSV that will cause an error
        csv = SimpleUploadedFile(
            "invalid.csv",
            str.encode(""),  # Empty CSV will trigger an error
            content_type="application/csv",
        )

        # Try to create cohort with invalid CSV
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_error", "csv": csv, "is_static": True},
            format="multipart",
        )

        # Should get an error response
        self.assertEqual(response.status_code, 400)

        # Check that no cohort was created with is_calculating stuck at True
        # (The cohort shouldn't be created at all, but if error handling was wrong
        # it might leave a cohort in calculating state)
        calculating_cohorts = Cohort.objects.filter(team=self.team, name="test_error", is_calculating=True)
        self.assertEqual(
            calculating_cohorts.count(),
            0,
            "No cohort should be left in calculating state after error",
        )

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_static_cohort_to_dynamic_cohort(
        self, patch_calculate_cohort, patch_calculate_cohort_from_list, patch_on_commit
    ):
        self.team.app_urls = ["http://somewebsite.com"]
        self.team.save()
        create_person(team=self.team, properties={"email": "email@example.org"})
        create_person(team=self.team, distinct_ids=["123"])
        create_person(team=self.team, distinct_ids=["456"])

        csv = SimpleUploadedFile(
            "example.csv",
            str.encode(
                """
User ID,
email@example.org,
123
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test", "csv": csv, "is_static": True},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(patch_calculate_cohort_from_list.call_count, 1)
        # After CSV upload, is_calculating should be True since processing starts immediately
        self.assertTrue(response.json()["is_calculating"])
        self.assertTrue(Cohort.objects.get(pk=response.json()["id"]).is_calculating)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{response.json()['id']}",
            {
                "is_static": False,
                "groups": [{"properties": [{"key": "email", "value": "email@example.org"}]}],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(patch_calculate_cohort.call_count, 1)

    @parameterized.expand(
        [
            ("exact substring", "Power users", "Power users"),
            ("partial word", "Power users", "Power"),
            ("typo / transposition via trigram", "Power users", "Pwoer users"),
            ("prefix-as-you-type", "Power users", "Pow"),
            ("case-insensitive lower", "Power users", "power users"),
            ("case-insensitive upper", "Power users", "POWER"),
        ]
    )
    def test_cohort_list_search_matches(self, _name, cohort_name, search):
        Cohort.objects.create(team=self.team, name=cohort_name, created_by=self.user)
        Cohort.objects.create(team=self.team, name="Totally unrelated", created_by=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?search={search}").json()
        result_names = [c["name"] for c in response["results"]]

        assert cohort_name in result_names, f"expected {cohort_name!r} for search {search!r}, got {result_names}"
        assert "Totally unrelated" not in result_names

    def test_cohort_list_search_no_match_returns_empty(self):
        Cohort.objects.create(team=self.team, name="Power users", created_by=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?search=zzzznomatch").json()

        assert response["results"] == []

    def test_cohort_list_search_hides_similar_when_exact_exists_but_falls_back_when_none(self):
        exact = Cohort.objects.create(team=self.team, name="marketing", created_by=self.user)
        similar = Cohort.objects.create(team=self.team, name="markteing", created_by=self.user)

        with_exact = self.client.get(f"/api/projects/{self.team.id}/cohorts?search=marketing").json()["results"]
        assert [c["id"] for c in with_exact] == [exact.id], "similar matches must be hidden when exact matches exist"
        assert with_exact[0]["search_match_type"] == "exact"

        # Delete the exact match; the fuzzy-only match must now surface as the fallback.
        exact.delete()
        without_exact = self.client.get(f"/api/projects/{self.team.id}/cohorts?search=marketing").json()["results"]
        assert [c["id"] for c in without_exact] == [similar.id]
        assert without_exact[0]["search_match_type"] == "similar"

    def test_cohort_list_omits_search_match_type_when_not_searching(self):
        Cohort.objects.create(team=self.team, name="Power users", created_by=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts").json()

        assert all("search_match_type" not in c for c in response["results"])

    @parameterized.expand(
        [
            ("at cap", 200, status.HTTP_200_OK),
            ("just over cap", 201, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_cohort_list_search_enforces_length_cap(self, _name, length, expected_status):
        Cohort.objects.create(team=self.team, name="Power users", created_by=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?search={'a' * length}")

        assert response.status_code == expected_status
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert "200 characters" in response.json()["detail"]

    @parameterized.expand([("whitespace", "%20%20"), ("empty", "")])
    def test_cohort_list_blank_search_keeps_default_ordering(self, _name, search):
        older = Cohort.objects.create(team=self.team, name="older", created_by=self.user)
        newer = Cohort.objects.create(team=self.team, name="newer", created_by=self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?search={search}").json()

        assert [c["id"] for c in response["results"]] == [newer.id, older.id]
        assert all("search_match_type" not in c for c in response["results"])

    def test_cohort_list_with_type_filter(self):
        create_person(team=self.team, properties={"prop": 5})

        # Create dynamic cohort
        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "dynamic_cohort", "groups": [{"properties": {"prop": 5}}]},
        )

        # Create static cohort
        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "static_cohort", "is_static": True},
        )

        # Test no filter returns both
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts").json()
        self.assertEqual(len(response["results"]), 2)

        # Test static filter
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?type=static").json()
        self.assertEqual(len(response["results"]), 1)
        self.assertEqual(response["results"][0]["name"], "static_cohort")
        self.assertTrue(response["results"][0]["is_static"])

        # Test dynamic filter
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?type=dynamic").json()
        self.assertEqual(len(response["results"]), 1)
        self.assertEqual(response["results"][0]["name"], "dynamic_cohort")
        self.assertFalse(response["results"][0]["is_static"])

    def test_cohort_list_with_created_by_filter(self):
        create_person(team=self.team, properties={"prop": 5})

        # Create cohorts by self.user
        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "self_user_cohort_1",
                "groups": [{"properties": {"prop": 5}}],
            },
        )

        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "self_user_cohort_2",
                "groups": [{"properties": {"prop": 5}}],
            },
        )
        other_user = User.objects.create_user(email="other@test.com", password="password", first_name="Other")
        other_user_cohort = Cohort.objects.create(
            team=self.team,
            name="other_user_cohort",
            created_by=other_user,
        )

        # Test no filter returns all cohorts
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts").json()
        self.assertEqual(len(response["results"]), 3)

        # Test filter by self.user's cohorts
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?created_by_id={self.user.id}").json()
        self.assertEqual(len(response["results"]), 2)
        for cohort in response["results"]:
            self.assertEqual(cohort["created_by"]["id"], self.user.id)
            self.assertEqual(cohort["name"][:-2], "self_user_cohort")

        # Test filter by other_user's cohorts
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?created_by_id={other_user.id}").json()
        self.assertEqual(len(response["results"]), 1)
        self.assertEqual(response["results"][0]["name"], other_user_cohort.name)

        # Test filter by blank user (should return no cohorts)
        blank_user = User.objects.create_user(email="blank@test.com", password="password", first_name="blank")
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?created_by_id={blank_user.id}").json()
        self.assertEqual(len(response["results"]), 0)

    def test_cohort_list_with_combined_filters(self):
        create_person(team=self.team, properties={"prop": 5})

        # Create dynamic cohort
        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "dynamic_test", "groups": [{"properties": {"prop": 5}}]},
        )

        # Create static cohort
        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "static_test", "is_static": True},
        )

        # Test combined type and search filters
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?type=dynamic&search=dynamic").json()
        self.assertEqual(len(response["results"]), 1)
        self.assertEqual(response["results"][0]["name"], "dynamic_test")
        self.assertFalse(response["results"][0]["is_static"])

        # Test combined filters with no matches
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?type=static&search=dynamic").json()
        self.assertEqual(len(response["results"]), 0)

        # Test all filters combined
        response = self.client.get(
            f"/api/projects/{self.team.id}/cohorts?type=static&search=static&created_by_id={self.user.id}"
        ).json()
        self.assertEqual(len(response["results"]), 1)
        self.assertEqual(response["results"][0]["name"], "static_test")
        self.assertTrue(response["results"][0]["is_static"])
        self.assertEqual(response["results"][0]["created_by"]["id"], self.user.id)

    @patch("posthog.api.cohort.report_user_action")
    def test_list_cohorts_excludes_behavioral_cohorts(self, patch_capture):
        # Create a regular cohort
        regular_cohort = Cohort.objects.create(
            team=self.team,
            name="regular cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "person", "key": "email", "value": "test@posthog.com"}],
                }
            },
        )

        # Create a behavioral cohort
        Cohort.objects.create(
            team=self.team,
            name="behavioral cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "type": "behavioral",
                                    "key": "$pageview",
                                    "value": "performed_event",
                                    "event_type": "events",
                                    "time_value": 30,
                                    "time_interval": "day",
                                }
                            ],
                        }
                    ],
                }
            },
        )

        # Test without filter
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 2)

        # Test with behavioral filter
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?hide_behavioral_cohorts=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], regular_cohort.id)

    def test_find_behavioral_cohorts_propagates_through_references(self):
        # Build an in-memory dependency graph (no DB needed): 1 is behavioral, 2->1,
        # 3->2 (both transitively affected), 4 unrelated. 5 is a behavioral realtime
        # cohort that has been backfilled, 6->5. 7 references both the exempt seed (5)
        # and a real seed (1), so it must stay excluded even when 5 is exempted.
        def make(cid: int, *, behavioral: bool = False, refs: tuple[int, ...] = (), realtime_backfilled: bool = False):
            values: list[dict] = []
            if behavioral:
                values.append({"type": "behavioral"})
            values += [{"type": "cohort", "value": str(ref)} for ref in refs]
            return Cohort(
                id=cid,
                team=self.team,
                is_static=False,
                filters={"properties": {"type": "OR", "values": values}},
                cohort_type=CohortType.REALTIME if realtime_backfilled else None,
                realtime_enabled_at=timezone.now() if realtime_backfilled else None,
                last_backfill_person_properties_at=timezone.now() if realtime_backfilled else None,
                last_backfill_events_at=timezone.now() if realtime_backfilled else None,
            )

        cohorts = {
            c.id: c
            for c in [
                make(1, behavioral=True),
                make(2, refs=(1,)),
                make(3, refs=(2,)),
                make(4),
                make(5, behavioral=True, realtime_backfilled=True),
                make(6, refs=(5,)),
                make(7, refs=(1, 5)),
            ]
        }
        # Without the realtime exemption, every behavioral cohort and its referrers are excluded.
        self.assertEqual(find_behavioral_cohorts(cohorts), {1, 2, 3, 5, 6, 7})
        # With it, 5 is flag-compatible (not a seed) and 6 only referenced 5, so both stay.
        # 7 still reaches real seed 1, so it remains excluded.
        self.assertEqual(find_behavioral_cohorts(cohorts, allow_realtime_backfilled=True), {1, 2, 3, 7})

    @patch("posthog.api.cohort.report_user_action")
    def test_basic_list_omits_heavy_fields(self, patch_capture):
        Cohort.objects.create(
            team=self.team,
            name="some cohort",
            filters={"properties": {"type": "OR", "values": [{"type": "person", "key": "email", "value": "a@b.com"}]}},
        )

        full = self.client.get(f"/api/projects/{self.team.id}/cohorts").json()["results"][0]
        self.assertIn("filters", full)

        basic = self.client.get(f"/api/projects/{self.team.id}/cohorts?basic=true").json()["results"][0]
        # `last_error_message` and `experiment_set` are dropped too — basic callers don't read
        # them, and keeping `last_error_message` would force the per-row CohortCalculationHistory
        # subquery back onto the hot path.
        for dropped in ("query", "groups", "last_error_message", "experiment_set"):
            self.assertNotIn(dropped, basic)
        # `filters` stays: the feature-flag intent warning reads it off the basic list to flag
        # behavioral cohorts. `is_calculating` drives the 5s repoll and `is_static` drives the
        # static-cohort flag warning — both now read only from the basic payload, so trimming
        # any of these silently breaks a feature. `realtime` feeds the flag picker's cohort rows
        # and the condition chip. Guard them here.
        for kept in ("id", "name", "count", "filters", "is_calculating", "is_static", "realtime"):
            self.assertIn(kept, basic)

    @patch("posthog.api.cohort.report_user_action")
    def test_basic_list_skips_error_and_experiment_queries(self, patch_capture):
        # The basic payload drops `last_error_message` and `experiment_set`, so it must not run
        # the per-row CohortCalculationHistory subquery or the experiment prefetch. Asserting on
        # the emitted SQL (not query count) is what catches it: the correlated subquery splices
        # into the enclosing SELECT rather than issuing its own, so a count wouldn't move. The
        # full path is the positive control, so a table rename can't make the negatives pass for
        # the wrong reason.
        Cohort.objects.create(
            team=self.team,
            name="some cohort",
            filters={"properties": {"type": "OR", "values": [{"type": "person", "key": "email", "value": "a@b.com"}]}},
        )

        with capture_db_queries() as full_ctx:
            self.client.get(f"/api/projects/{self.team.id}/cohorts")
        full_sql = " ".join(q["sql"] for q in full_ctx.captured_queries)
        self.assertIn("posthog_cohortcalculationhistory", full_sql)
        self.assertIn("posthog_experiment", full_sql)

        with capture_db_queries() as basic_ctx:
            self.client.get(f"/api/projects/{self.team.id}/cohorts?basic=true")
        basic_sql = " ".join(q["sql"] for q in basic_ctx.captured_queries)
        self.assertNotIn("posthog_cohortcalculationhistory", basic_sql)
        self.assertNotIn("posthog_experiment", basic_sql)

    @patch("posthog.api.cohort.is_realtime_cohort_flag_targeting_enabled")
    @patch("posthog.api.cohort.report_user_action")
    def test_realtime_readiness_is_served_only_where_the_pipeline_runs(self, patch_capture, mock_flag_enabled):
        # The wiring guard for the derived state: a realtime team in the rollout gets it on both the
        # list and the detail response, and every other team, and every user outside the rollout,
        # gets null rather than a state its flags can't read.
        mock_flag_enabled.return_value = True
        cohort = Cohort.objects.create(
            team=self.team,
            name="realtime cohort",
            cohort_type=CohortType.REALTIME,
            realtime_enabled_at=timezone.now(),
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {"type": "behavioral", "key": "$pageview", "event_type": "events", "value": "performed_event"}
                    ],
                }
            },
        )

        with self.settings(REALTIME_COHORT_TEAM_ALLOWLIST="all"):
            detail = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/").json()
            listed = self.client.get(f"/api/projects/{self.team.id}/cohorts").json()["results"][0]
            # The basic payload is what `cohortsById` is built from, so it is where the flag
            # picker's rows and the condition link's bolt read the state.
            basic = self.client.get(f"/api/projects/{self.team.id}/cohorts?basic=true").json()["results"][0]
        self.assertEqual(detail["realtime"]["state"], "needs_attention")
        self.assertEqual(listed["realtime"]["state"], "needs_attention")
        self.assertEqual(basic["realtime"]["state"], "needs_attention")

        with self.settings(REALTIME_COHORT_TEAM_ALLOWLIST="none"):
            detail = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/").json()
        self.assertIsNone(detail["realtime"])

        mock_flag_enabled.return_value = False
        with self.settings(REALTIME_COHORT_TEAM_ALLOWLIST="all"):
            detail = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/").json()
            listed = self.client.get(f"/api/projects/{self.team.id}/cohorts").json()["results"][0]
        self.assertIsNone(detail["realtime"])
        self.assertIsNone(listed["realtime"])

    @patch("posthog.api.cohort.is_realtime_cohort_flag_targeting_enabled")
    @patch("posthog.api.cohort.report_user_action")
    def test_realtime_readiness_is_resolved_once_for_a_whole_list_page(self, patch_capture, mock_flag_enabled):
        # `CohortListSerializer` is the only thing that makes this per page rather than per row, and
        # dropping it changes no JSON: `get_realtime` falls back to resolving the row on its own. The
        # flag picker's cohort typeahead hits this endpoint on every keystroke.
        mock_flag_enabled.return_value = True
        behavioral_filters = {
            "properties": {
                "type": "AND",
                "values": [
                    {"type": "behavioral", "key": "$pageview", "event_type": "events", "value": "performed_event"}
                ],
            }
        }
        # Two cohorts mid-build, or per row and per page are the same number. A debounce key is the
        # cheapest way to put a cohort in that state, with no backfill run to set up.
        for index in range(2):
            cohort = Cohort.objects.create(
                team=self.team,
                name=f"realtime cohort {index}",
                cohort_type=CohortType.REALTIME,
                realtime_enabled_at=timezone.now(),
                filters=behavioral_filters,
            )
            get_redis_client().set(
                cohort_backfill_pending_key(cohort.id, CohortBackfillKind.BEHAVIORAL),
                CohortBackfillTrigger.COHORT_CREATED,
                ex=300,
            )

        with self.settings(REALTIME_COHORT_TEAM_ALLOWLIST="all"):
            with capture_db_queries() as ctx:
                response = self.client.get(f"/api/projects/{self.team.id}/cohorts").json()

        self.assertEqual([row["realtime"]["state"] for row in response["results"]], ["building", "building"])
        # Counting the queries that touch the participation table, not substrings of one joined
        # string: Django qualifies every selected column with the table name.
        self.assertEqual(sum("cohort_backfill_run_cohorts" in query["sql"] for query in ctx.captured_queries), 1)

    @patch("posthog.api.cohort.report_user_action")
    def test_basic_is_ignored_on_detail_fetch(self, patch_capture):
        # `basic` only trims the list. A detail fetch must keep `filters` so the
        # cohort editor (which reads them) isn't broken if `?basic=true` leaks through.
        cohort = Cohort.objects.create(
            team=self.team,
            name="some cohort",
            filters={"properties": {"type": "OR", "values": [{"type": "person", "key": "email", "value": "a@b.com"}]}},
        )
        detail = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/?basic=true").json()
        self.assertIn("filters", detail)
        self.assertIn("query", detail)
        self.assertIn("groups", detail)

    @patch("posthog.api.cohort.report_user_action")
    def test_list_cohorts_excludes_nested_behavioral_cohorts(self, patch_capture):
        # Create a behavioral cohort
        behavioral_cohort = Cohort.objects.create(
            team=self.team,
            name="behavioral cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "behavioral",
                            "key": "$pageview",
                            "value": "performed_event",
                            "event_type": "events",
                            "time_value": 30,
                            "time_interval": "day",
                        }
                    ],
                }
            },
        )

        # Create a cohort that references the behavioral cohort
        Cohort.objects.create(
            team=self.team,
            name="cohort with nested behavioral",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "cohort",
                            "value": str(behavioral_cohort.pk),
                        }
                    ],
                }
            },
        )

        # Create a regular cohort
        regular_cohort = Cohort.objects.create(
            team=self.team,
            name="regular cohort not behavioral",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "person", "key": "email", "value": "test@posthog.com"}],
                }
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?hide_behavioral_cohorts=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], regular_cohort.id)

    @patch("posthog.api.cohort.report_user_action")
    def test_static_cohort_with_behavioral_filters_not_excluded(self, patch_capture):
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="static behavioral cohort",
            is_static=True,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "type": "behavioral",
                                    "key": "$pageview",
                                    "value": "performed_event",
                                    "event_type": "events",
                                    "time_value": 30,
                                    "time_interval": "day",
                                }
                            ],
                        }
                    ],
                }
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?hide_behavioral_cohorts=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = {r["id"] for r in response.json()["results"]}
        self.assertIn(static_cohort.id, result_ids)

    @patch("posthog.api.cohort.report_user_action")
    def test_dynamic_cohort_referencing_static_behavioral_cohort_not_excluded(self, patch_capture):
        static_behavioral = Cohort.objects.create(
            team=self.team,
            name="static behavioral cohort",
            is_static=True,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "behavioral",
                            "key": "$pageview",
                            "value": "performed_event",
                            "event_type": "events",
                            "time_value": 30,
                            "time_interval": "day",
                        }
                    ],
                }
            },
        )

        parent_cohort = Cohort.objects.create(
            team=self.team,
            name="dynamic cohort referencing static behavioral",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {"type": "cohort", "key": "id", "value": str(static_behavioral.pk)},
                    ],
                }
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?hide_behavioral_cohorts=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = {r["id"] for r in response.json()["results"]}
        self.assertIn(static_behavioral.id, result_ids)
        self.assertIn(parent_cohort.id, result_ids)

    @parameterized.expand(
        [
            ("realtime_backfilled_flag_on", CohortType.REALTIME, True, True, True),
            ("realtime_not_backfilled_flag_on", CohortType.REALTIME, False, True, False),
            ("realtime_backfilled_flag_off", CohortType.REALTIME, True, False, False),
        ]
    )
    @patch("posthog.api.cohort.is_realtime_cohort_flag_targeting_enabled")
    @patch("posthog.api.cohort.report_user_action")
    def test_behavioral_cohort_dropdown_visibility(
        self,
        _name,
        cohort_type,
        is_backfilled,
        flag_enabled,
        expect_behavioral_visible,
        patch_capture,
        mock_flag,
    ):
        mock_flag.return_value = flag_enabled

        behavioral_cohort = Cohort.objects.create(
            team=self.team,
            name="behavioral cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "behavioral",
                            "key": "$pageview",
                            "value": "performed_event",
                            "event_type": "events",
                            "time_value": 30,
                            "time_interval": "day",
                        }
                    ],
                }
            },
            cohort_type=cohort_type,
            realtime_enabled_at=datetime.now() if is_backfilled else None,
            last_backfill_person_properties_at=datetime.now() if is_backfilled else None,
            last_backfill_events_at=datetime.now() if is_backfilled else None,
        )

        regular_cohort = Cohort.objects.create(
            team=self.team,
            name="regular cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "person", "key": "email", "value": "test@posthog.com"}],
                }
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?hide_behavioral_cohorts=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = {r["id"] for r in response.json()["results"]}
        self.assertIn(regular_cohort.id, result_ids)
        if expect_behavioral_visible:
            self.assertIn(behavioral_cohort.id, result_ids)
        else:
            self.assertNotIn(behavioral_cohort.id, result_ids)

    @patch("posthog.api.cohort.is_realtime_cohort_flag_targeting_enabled")
    @patch("posthog.api.cohort.report_user_action")
    def test_nested_cohort_with_flag_compatible_leaf_visible_when_flag_on(
        self,
        patch_capture,
        mock_flag,
    ):
        """A non-behavioral parent cohort that references a realtime+backfilled behavioral
        leaf cohort should appear in the dropdown when the feature flag is enabled, because the
        leaf is removed from affected_cohorts before graph propagation."""
        mock_flag.return_value = True

        # Leaf: realtime+backfilled behavioral cohort
        leaf_cohort = Cohort.objects.create(
            team=self.team,
            name="behavioral leaf",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "behavioral",
                            "key": "$pageview",
                            "value": "performed_event",
                            "event_type": "events",
                            "time_value": 30,
                            "time_interval": "day",
                        }
                    ],
                }
            },
            cohort_type=CohortType.REALTIME,
            realtime_enabled_at=datetime.now(),
            last_backfill_person_properties_at=datetime.now(),
            last_backfill_events_at=datetime.now(),
        )

        # Parent: non-behavioral cohort that references the leaf
        parent_cohort = Cohort.objects.create(
            team=self.team,
            name="parent referencing behavioral leaf",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {"type": "cohort", "key": "id", "value": leaf_cohort.pk},
                    ],
                }
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts?hide_behavioral_cohorts=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        result_ids = {r["id"] for r in response.json()["results"]}

        # Both should appear: the leaf is flag-compatible, so neither it nor its parent is affected
        self.assertIn(leaf_cohort.id, result_ids)
        self.assertIn(parent_cohort.id, result_ids)

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    def test_cohort_activity_log(self, patch_on_commit):
        self.team.app_urls = ["http://somewebsite.com"]
        self.team.save()
        create_person(team=self.team, properties={"prop": 5})
        create_person(team=self.team, properties={"prop": 6})

        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": [{"properties": {"prop": "5"}}]},
        )

        cohort = Cohort.objects.filter(team=self.team).last()
        assert cohort is not None

        self.assert_cohort_activity(
            cohort_id=cohort.pk,
            expected=[
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "created",
                    "scope": "Cohort",
                    "item_id": str(cohort.pk),
                    "detail": {
                        "changes": None,
                        "trigger": None,
                        "name": "whatever",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": mock.ANY,
                }
            ],
        )

        self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={"name": "woohoo", "groups": [{"properties": {"prop": "6"}}]},
        )
        cohort.refresh_from_db()
        assert cohort.name == "woohoo"

        self.assert_cohort_activity(
            cohort_id=cohort.pk,
            expected=[
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "updated",
                    "scope": "Cohort",
                    "item_id": str(cohort.pk),
                    "detail": {
                        "changes": [
                            {
                                "type": "Cohort",
                                "action": "changed",
                                "field": "name",
                                "before": "whatever",
                                "after": "woohoo",
                            },
                            {
                                "type": "Cohort",
                                "action": "changed",
                                "field": "groups",
                                "before": [
                                    {
                                        "days": None,
                                        "count": None,
                                        "label": None,
                                        "end_date": None,
                                        "event_id": None,
                                        "action_id": None,
                                        "properties": {"prop": "5"},
                                        "start_date": None,
                                        "count_operator": None,
                                    }
                                ],
                                "after": [{"properties": {"prop": "6"}}],
                            },
                            {
                                "type": "Cohort",
                                "action": "changed",
                                "field": "filters",
                                "before": mock.ANY,
                                "after": mock.ANY,
                            },
                        ],
                        "trigger": None,
                        "name": "woohoo",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": mock.ANY,
                },
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "created",
                    "scope": "Cohort",
                    "item_id": str(cohort.pk),
                    "detail": {
                        "changes": None,
                        "trigger": None,
                        "name": "whatever",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": mock.ANY,
                },
            ],
        )

    def test_create_static_cohort_activity_log(self):
        """
        Test that creating a static cohort creates an activity log entry that does not include 'changes' in the detail.
        Previously, 'changes' included all the users added to the cohort, which could be very large and cause exceptions
        while propagating the activity log entry.
        """

        num_people = 3
        person_uuids = []
        for i in range(num_people):
            person = create_person(
                team=self.team,
                distinct_ids=[f"user_{i}"],
                properties={"email": f"user{i}@example.com"},
            )
            person_uuids.append(str(person.uuid))

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "my static cohort",
                "is_static": True,
                "_create_static_person_ids": person_uuids[:num_people],
            },
        )

        self.assertEqual(response.status_code, 201)
        cohort_id = response.json()["id"]

        self.assert_cohort_activity(
            cohort_id=cohort_id,
            expected=[
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "created",
                    "scope": "Cohort",
                    "item_id": str(cohort_id),
                    "detail": {
                        "trigger": None,
                        "changes": None,
                        "name": "my static cohort",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": mock.ANY,
                }
            ],
        )

    def test_update_static_cohort_activity_log(self):
        """
        Test that updating a static cohort with people does not load all people into memory.
        Previously, updating cohorts called to_dict() which loaded all people, causing timeouts
        and database connection errors for large cohorts.
        """
        num_people = 10
        person_uuids = []
        for i in range(num_people):
            person = create_person(
                team=self.team,
                distinct_ids=[f"user_{i}"],
                properties={"email": f"user{i}@example.com"},
            )
            person_uuids.append(str(person.uuid))

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "my large cohort",
                "is_static": True,
                "_create_static_person_ids": person_uuids,
            },
        )

        self.assertEqual(response.status_code, 201)
        cohort_id = response.json()["id"]

        # Update the cohort - this should not load all people into memory
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            {
                "name": "renamed large cohort",
                "description": "A cohort with many people",
            },
        )

        self.assertEqual(response.status_code, 200)

        # Verify the activity log was created with changes tracked
        self.assert_cohort_activity(
            cohort_id=cohort_id,
            expected=[
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "updated",
                    "scope": "Cohort",
                    "item_id": str(cohort_id),
                    "detail": {
                        "trigger": None,
                        "changes": [
                            {
                                "type": "Cohort",
                                "action": "changed",
                                "field": "name",
                                "before": "my large cohort",
                                "after": "renamed large cohort",
                            },
                            {
                                "type": "Cohort",
                                "action": "changed",
                                "field": "description",
                                "before": "",
                                "after": "A cohort with many people",
                            },
                        ],
                        "name": "renamed large cohort",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": mock.ANY,
                },
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "created",
                    "scope": "Cohort",
                    "item_id": str(cohort_id),
                    "detail": {
                        "trigger": None,
                        "changes": None,
                        "name": "my large cohort",
                        "short_id": None,
                        "type": None,
                    },
                    "created_at": mock.ANY,
                },
            ],
        )

    def test_csv_export_new(self):
        # Test 100s of distinct_ids, we only want ~10
        create_person(
            distinct_ids=["person3"] + [f"person_{i}" for i in range(4, 100)],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        create_person(
            distinct_ids=["person1"],
            team_id=self.team.pk,
            properties={"$some_prop": "something", "email": "test@test.com"},
        )
        create_person(distinct_ids=["person2"], team_id=self.team.pk, properties={})
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            name="cohort1",
        )
        cohort.calculate_people_ch(pending_version=0)

        lines = self._get_export_output(f"/api/cohort/{cohort.pk}/persons")
        headers = lines[0].split(",")
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[1].split(",")[headers.index("email")], "test@test.com")
        self.assertEqual(lines[0].count("distinct_id"), 10)

    def test_filter_by_cohort(self):
        _create_person(team=self.team, distinct_ids=[f"fake"], properties={})
        for i in range(150):
            _create_person(
                team=self.team,
                distinct_ids=[f"person_{i}"],
                properties={"$os": "Chrome"},
            )

        flush_persons_and_events()
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$os", "value": "Chrome", "type": "person"}]}],
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self.client.get(f"/api/cohort/{cohort.pk}/persons")
        self.assertEqual(len(response.json()["results"]), 100, response)

        response = self.client.get(response.json()["next"])
        self.assertEqual(len(response.json()["results"]), 50, response)

    @parameterized.expand(
        [
            ("hogql", {"type": "hogql", "key": "properties.$browser = 'Safari'"}),
            ("type_less_person", {"key": "$browser", "value": "Safari"}),
            ("person", {"key": "$browser", "value": "Safari", "type": "person"}),
        ]
    )
    def test_filter_by_prop_without_an_operator(self, _name: str, prop: dict):
        for i in range(5):
            _create_person(
                team=self.team,
                distinct_ids=[f"person_{i}"],
                properties={"$os": "Chrome"},
            )

        _create_person(
            team=self.team,
            distinct_ids=["target"],
            properties={"$os": "Chrome", "$browser": "Safari"},
        )

        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$os", "value": "Chrome", "type": "person"}]}],
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self.client.get(f"/api/cohort/{cohort.pk}/persons?properties=%s" % (json.dumps([prop])))
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(len(response.json()["results"]), 1, response)

    @parameterized.expand(
        [
            ("without_query_read", ["cohort:read", "person:read"], 403),
            ("with_query_read", ["cohort:read", "person:read", "query:read"], 200),
        ]
    )
    def test_hogql_property_filter_needs_query_read_scope(self, _name: str, scopes: list[str], expected_status: int):
        cohort = Cohort.objects.create(team=self.team, is_static=True)
        key = self.create_personal_api_key_with_scopes(scopes)
        properties = json.dumps([{"type": "hogql", "key": "1 = 1"}])

        response = self.client.get(
            f"/api/cohort/{cohort.pk}/persons", {"properties": properties}, headers={"authorization": f"Bearer {key}"}
        )

        self.assertEqual(response.status_code, expected_status, response.content)

    def test_filter_by_cohort_prop_from_clickhouse(self):
        for i in range(5):
            _create_person(
                team=self.team,
                distinct_ids=[f"person_{i}"],
                properties={"$os": "Chrome"},
            )

        _create_person(
            team=self.team,
            distinct_ids=[f"target"],
            properties={"$os": "Chrome", "$browser": "Safari"},
        )
        _create_person(
            team=self.team,
            distinct_ids=[f"not_target"],
            properties={"$os": "Something else", "$browser": "Safari"},
        )

        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$os", "value": "Chrome", "type": "person"}]}],
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self.client.get(
            f"/api/cohort/{cohort.pk}/persons?properties=%s"
            % (json.dumps([{"key": "$browser", "value": "Safari", "type": "person"}]))
        )
        self.assertEqual(len(response.json()["results"]), 1, response)

    def test_filter_by_cohort_search(self):
        for i in range(5):
            _create_person(
                team=self.team,
                distinct_ids=[f"person_{i}"],
                properties={"$os": "Chrome"},
            )

        _create_person(
            team=self.team,
            distinct_ids=[f"target"],
            properties={"$os": "Chrome", "$browser": "Safari"},
        )
        flush_persons_and_events()

        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$os", "value": "Chrome", "type": "person"}]}],
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self.client.get(f"/api/cohort/{cohort.pk}/persons?search=target")
        self.assertEqual(len(response.json()["results"]), 1, response)

    def test_filter_by_static_cohort(self):
        create_person(team_id=self.team.pk, distinct_ids=["1"])
        create_person(team_id=self.team.pk, distinct_ids=["123"])
        create_person(team_id=self.team.pk, distinct_ids=["2"])
        # Team leakage
        team2 = Team.objects.create(organization=self.organization)
        create_person(team=team2, distinct_ids=["1"])

        cohort = Cohort.objects.create(team=self.team, groups=[], is_static=True, last_calculation=timezone.now())
        cohort.insert_users_by_list(["1", "123"])

        response = self.client.get(f"/api/cohort/{cohort.pk}/persons")
        self.assertEqual(len(response.json()["results"]), 2, response)

    def test_cohort_persons_paginate_newest_created_first(self):
        # Members must paginate by created_at DESC (newest first), matching the legacy PersonQuery order.
        # `created_at` order is deliberately decorrelated from insertion order (id) so that the
        # ActorsQuery default (id ASC) produces a different first page than the required order —
        # otherwise this regression is invisible (get_serialized_people re-sorts each page by
        # created_at DESC, so a single page always *looks* correctly ordered).
        created_at_by_label = {"a": "2021-01-02", "b": "2021-01-04", "c": "2021-01-01", "d": "2021-01-03"}
        uuid_by_label = {}
        for label in ["a", "b", "c", "d"]:  # insertion order → ascending id
            with time_machine.travel(created_at_by_label[label], tick=False):
                person = create_person(team=self.team, distinct_ids=[label], properties={"$os": "Chrome"})
                uuid_by_label[label] = str(person.uuid)

        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$os", "value": "Chrome", "type": "person"}]}],
        )
        cohort.calculate_people_ch(pending_version=0)

        paged_ids: list[str] = []
        url: Optional[str] = f"/api/cohort/{cohort.pk}/persons?limit=2"
        while url:
            page = self.client.get(url).json()
            paged_ids += [row["id"] for row in page["results"]]
            url = page["next"]

        expected = [uuid_by_label[label] for label in ["b", "d", "a", "c"]]  # created_at DESC
        self.assertEqual(paged_ids, expected)

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.chain")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.si")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_creating_update_and_calculating_with_cycle(
        self,
        patch_calculate_cohort_delay,
        patch_calculate_cohort_si,
        patch_chain,
        patch_capture,
        patch_on_commit,
    ):
        mock_chain_instance = MagicMock()
        patch_chain.return_value = mock_chain_instance

        # Count total calculation calls (both delay and chain)
        def get_total_calculation_calls():
            return patch_calculate_cohort_delay.call_count + patch_chain.call_count

        # Cohort A
        response_a = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "cohort A", "groups": [{"properties": {"team_id": 5}}]},
        )
        self.assertEqual(get_total_calculation_calls(), 1)

        # Cohort B that depends on Cohort A
        response_b = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort B",
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "cohort",
                                "value": response_a.json()["id"],
                                "key": "id",
                            }
                        ]
                    }
                ],
            },
        )
        self.assertEqual(get_total_calculation_calls(), 2)

        # Cohort C that depends on Cohort B
        response_c = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort C",
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "cohort",
                                "value": response_b.json()["id"],
                                "key": "id",
                            }
                        ]
                    }
                ],
            },
        )
        self.assertEqual(get_total_calculation_calls(), 3)

        # Update Cohort A to depend on Cohort C
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{response_a.json()['id']}",
            data={
                "name": "Cohort A, reloaded",
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "cohort",
                                "value": response_c.json()["id"],
                                "key": "id",
                            }
                        ]
                    }
                ],
            },
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertLessEqual(
            {
                "detail": "Cohorts cannot reference other cohorts in a loop.",
                "type": "validation_error",
            }.items(),
            response.json().items(),
        )
        self.assertEqual(get_total_calculation_calls(), 3)

        # Update Cohort A to depend on Cohort A itself
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{response_a.json()['id']}",
            data={
                "name": "Cohort A, reloaded",
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "cohort",
                                "value": response_a.json()["id"],
                                "key": "id",
                            }
                        ]
                    }
                ],
            },
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertLessEqual(
            {
                "detail": "Cohorts cannot reference other cohorts in a loop.",
                "type": "validation_error",
            }.items(),
            response.json().items(),
        )
        self.assertEqual(get_total_calculation_calls(), 3)

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.chain")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.si")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_creating_update_with_non_directed_cycle(
        self,
        patch_calculate_cohort_delay,
        patch_calculate_cohort_si,
        patch_chain,
        patch_capture,
        patch_on_commit,
    ):
        mock_chain_instance = MagicMock()
        patch_chain.return_value = mock_chain_instance

        # Count total calculation calls (both delay and chain)
        def get_total_calculation_calls():
            return patch_calculate_cohort_delay.call_count + patch_chain.call_count

        # Cohort A
        response_a = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "cohort A", "groups": [{"properties": {"team_id": 5}}]},
        )
        self.assertEqual(get_total_calculation_calls(), 1)

        # Cohort B that depends on Cohort A
        response_b = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort B",
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "cohort",
                                "value": response_a.json()["id"],
                                "key": "id",
                            }
                        ]
                    }
                ],
            },
        )
        self.assertEqual(get_total_calculation_calls(), 2)

        # Cohort C that depends on both Cohort A & B
        response_c = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort C",
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "cohort",
                                "value": response_b.json()["id"],
                                "key": "id",
                            },
                            {
                                "type": "cohort",
                                "value": response_a.json()["id"],
                                "key": "id",
                            },
                        ]
                    }
                ],
            },
        )
        self.assertEqual(get_total_calculation_calls(), 3)

        # Update Cohort C
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{response_c.json()['id']}",
            data={
                "name": "Cohort C, reloaded",
            },
        )
        # it's not a loop because C depends on A & B, B depends on A, and A depends on nothing.
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(get_total_calculation_calls(), 4)

    @parameterized.expand(
        [
            (
                "missing_id_in_legacy_groups_on_update",
                "update",
                "groups",
                "missing",
                "Cohort with id 99999 does not exist. Choose another cohort or remove this criterion.",
            ),
            (
                "missing_id_on_create",
                "create",
                "filters",
                "missing",
                "Cohort with id 99999 does not exist. Choose another cohort or remove this criterion.",
            ),
            (
                "missing_id_on_update",
                "update",
                "filters",
                "missing",
                "Cohort with id 99999 does not exist. Choose another cohort or remove this criterion.",
            ),
            (
                "deleted_cohort_on_update",
                "update",
                "filters",
                "deleted",
                "Cohort 'Retired cohort' (ID {id}) has been deleted. Choose another cohort or remove this criterion.",
            ),
            (
                "deleted_cohort_on_create",
                "create",
                "filters",
                "deleted",
                "Cohort 'Retired cohort' (ID {id}) has been deleted. Choose another cohort or remove this criterion.",
            ),
            (
                "deleted_cohort_on_create_of_deleted_cohort",
                "create_deleted",
                "filters",
                "deleted",
                "Cohort 'Retired cohort' (ID {id}) has been deleted. Choose another cohort or remove this criterion.",
            ),
            (
                "static_cohort_turned_dynamic",
                "reactivate_static",
                "filters",
                "deleted",
                "Cohort 'Retired cohort' (ID {id}) has been deleted. Choose another cohort or remove this criterion.",
            ),
            (
                "restore_of_cohort_that_includes_deleted_cohort",
                "restore",
                "filters",
                "deleted",
                "This cohort includes cohort 'Retired cohort' (ID {id}), which has been deleted. Restore that cohort first.",
            ),
            (
                "restore_of_cohort_that_includes_missing_cohort",
                "restore",
                "filters",
                "missing",
                "This cohort can't be restored because it includes cohort with id 99999, which does not exist. Create a new cohort instead.",
            ),
        ]
    )
    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_saving_a_reference_to_a_missing_or_deleted_cohort_is_rejected(
        self,
        _name,
        save,
        field,
        target,
        expected_detail,
        patch_calculate_cohort,
        patch_capture,
        patch_on_commit,
    ):
        retired = Cohort.objects.create(
            team=self.team,
            name="Retired cohort",
            deleted=True,
            # _validate_nested_cohort_behavioral_filters rejects a behavioral cohort. The deleted_cohort_on_update row fails if its lookup stops excluding deleted cohorts.
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {
                                    "type": "behavioral",
                                    "key": "$pageview",
                                    "value": "performed_event",
                                    "event_type": "events",
                                    "time_value": 1,
                                    "time_interval": "day",
                                }
                            ],
                        }
                    ],
                }
            },
        )
        target_id = 99999 if target == "missing" else retired.pk
        criteria: dict[str, Any] = (
            {"groups": [{"properties": [{"type": "cohort", "key": "id", "value": str(target_id)}]}]}
            if field == "groups"
            else {
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [{"type": "AND", "values": [{"type": "cohort", "key": "id", "value": target_id}]}],
                    }
                }
            }
        )
        cohorts_url = f"/api/projects/{self.team.id}/cohorts"

        if save == "create":
            response = self.client.post(cohorts_url, data={"name": "cohort A", **criteria})
        elif save == "create_deleted":
            response = self.client.post(cohorts_url, data={"name": "cohort A", "deleted": True, **criteria})
        elif save == "update":
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A")
            # _validate_nested_cohort_behavioral_filters runs only on a PATCH or PUT to a cohort that an active flag uses.
            FeatureFlag.objects.create(
                team=self.team,
                key="cohort-flag",
                created_by=self.user,
                filters={"groups": [{"properties": [{"key": "id", "value": cohort_a.pk, "type": "cohort"}]}]},
            )
            response = self.client.patch(
                f"{cohorts_url}/{cohort_a.pk}", data={"name": "cohort A, reloaded", **criteria}
            )
        elif save == "reactivate_static":
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A", is_static=True, **criteria)
            response = self.client.patch(f"{cohorts_url}/{cohort_a.pk}", data={"is_static": False})
        else:
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A", deleted=True, **criteria)
            response = self.client.patch(f"{cohorts_url}/{cohort_a.pk}", data={"deleted": False})

        self.assertEqual(response.status_code, 400, response.content)
        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "cohort_does_not_exist",
                "detail": expected_detail.format(id=target_id),
            }.items(),
            response.json().items(),
        )
        self.assertEqual(patch_calculate_cohort.call_count, 0)

    @parameterized.expand(
        [
            ("create", "create", False, None),
            ("create_from_legacy_groups", "create_groups", False, None),
            ("update_adds_reference", "update", False, None),
            ("update_drops_a_criterion_beside_a_stored_reference", "update_keeping_reference", False, None),
            ("update_changes_a_literal_value_beside_a_stored_reference", "update_literal_value", False, None),
            ("delete_that_adds_reference", "delete", False, None),
            ("static_cohort_turned_dynamic", "reactivate_static", False, None),
            ("static_cohort_turned_dynamic_with_dynamic_cohort_leaf", "reactivate_static_dynamic_leaf", False, None),
            ("static_cohort_turned_dynamic_by_a_multipart_put", "reactivate_static_multipart", False, None),
            ("restore", "restore", False, None),
            ("rename_resending_unchanged_criteria", "rename", False, 200),
            ("rename_resending_unchanged_legacy_groups", "rename_groups", False, 200),
            ("viewable_cohort", "create", True, 201),
        ]
    )
    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_including_a_cohort_requires_view_access(
        self, _name, save, viewable, expected_status, patch_calculate_cohort, patch_capture, patch_on_commit
    ):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        # A cohort's creator keeps access, so another member creates the included cohort.
        private = Cohort.objects.create(
            team=self.team,
            name="Private cohort",
            groups=[{"properties": [{"key": "email", "value": "x@example.com", "type": "person"}]}],
            created_by=self._create_user("cohort-owner@example.com"),
        )
        if not viewable:
            create_access_control(
                team_id=self.team.id,
                resource="cohort",
                resource_id=str(private.pk),
                access_level="none",
                organization_member_id=self.organization_membership.id,
            )
        filters = {
            "properties": {
                "type": "AND",
                "values": [{"type": "AND", "values": [{"type": "cohort", "key": "id", "value": private.pk}]}],
            }
        }
        cohorts_url = f"/api/projects/{self.team.id}/cohorts"

        if save == "create":
            response = self.client.post(cohorts_url, data={"name": "cohort A", "filters": filters}, format="json")
        elif save == "create_groups":
            groups = [{"properties": [{"type": "cohort", "key": "id", "value": str(private.pk)}]}]
            response = self.client.post(cohorts_url, data={"name": "cohort A", "groups": groups}, format="json")
        elif save == "update":
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A", created_by=self.user)
            response = self.client.patch(f"{cohorts_url}/{cohort_a.pk}", data={"filters": filters}, format="json")
        elif save == "update_keeping_reference":
            email_criterion = {"type": "person", "key": "email", "value": "x@example.com", "operator": "exact"}
            stored = {
                "properties": {
                    "type": "OR",
                    "values": [
                        {"type": "AND", "values": [{"type": "cohort", "key": "id", "value": private.pk}]},
                        {"type": "AND", "values": [email_criterion]},
                    ],
                }
            }
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A", filters=stored, created_by=self.user)
            response = self.client.patch(f"{cohorts_url}/{cohort_a.pk}", data={"filters": filters}, format="json")
        elif save == "update_literal_value":

            def marker_criteria(value: dict) -> dict:
                marker = {"type": "person", "key": "marker", "value": value, "operator": "icontains"}
                return {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {"type": "AND", "values": [{"type": "cohort", "key": "id", "value": private.pk}]},
                            {"type": "AND", "values": [marker]},
                        ],
                    }
                }

            cohort_a = Cohort.objects.create(
                team=self.team,
                name="cohort A",
                filters=marker_criteria({"bytecode": "public"}),
                created_by=self.user,
            )
            response = self.client.patch(
                f"{cohorts_url}/{cohort_a.pk}",
                data={"filters": marker_criteria({"bytecode": "other"})},
                format="json",
            )
        elif save == "delete":
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A", created_by=self.user)
            response = self.client.patch(
                f"{cohorts_url}/{cohort_a.pk}", data={"deleted": True, "filters": filters}, format="json"
            )
        elif save == "reactivate_static":
            cohort_a = Cohort.objects.create(
                team=self.team, name="cohort A", is_static=True, filters=filters, created_by=self.user
            )
            response = self.client.patch(f"{cohorts_url}/{cohort_a.pk}", data={"is_static": False}, format="json")
        elif save == "reactivate_static_multipart":
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A", is_static=True, created_by=self.user)
            # DRF reads the is_static that this form leaves out as false.
            response = self.client.put(
                f"{cohorts_url}/{cohort_a.pk}",
                data={"name": "cohort A", "filters": json.dumps(filters)},
                format="multipart",
            )
        elif save == "reactivate_static_dynamic_leaf":
            groups = [{"properties": [{"type": "dynamic-cohort", "key": "id", "value": private.pk}]}]
            cohort_a = Cohort.objects.create(
                team=self.team, name="cohort A", is_static=True, groups=groups, created_by=self.user
            )
            response = self.client.patch(f"{cohorts_url}/{cohort_a.pk}", data={"is_static": False}, format="json")
        elif save == "rename":
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A", filters=filters, created_by=self.user)
            response = self.client.patch(
                f"{cohorts_url}/{cohort_a.pk}", data={"name": "cohort A, renamed", "filters": filters}, format="json"
            )
        elif save == "rename_groups":
            groups = [{"properties": [{"type": "cohort", "key": "id", "value": str(private.pk)}]}]
            cohort_a = Cohort.objects.create(team=self.team, name="cohort A", groups=groups, created_by=self.user)
            response = self.client.patch(
                f"{cohorts_url}/{cohort_a.pk}", data={"name": "cohort A, renamed", "groups": groups}, format="json"
            )
        else:
            cohort_a = Cohort.objects.create(
                team=self.team, name="cohort A", deleted=True, filters=filters, created_by=self.user
            )
            response = self.client.patch(f"{cohorts_url}/{cohort_a.pk}", data={"deleted": False}, format="json")

        if expected_status is not None:
            self.assertEqual(response.status_code, expected_status, response.content)
            return
        expected_detail = (
            f"This cohort can't be restored because it includes cohort with id {private.pk}, which you don't have access to."
            if save == "restore"
            else f"You don't have access to cohort with id {private.pk}. Choose another cohort or remove this criterion."
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertLessEqual(
            {"type": "validation_error", "code": "cohort_access_denied", "detail": expected_detail}.items(),
            response.json().items(),
        )
        self.assertEqual(patch_calculate_cohort.call_count, 0)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_deleted_cohort_error_hides_name_of_cohort_the_member_cannot_view(
        self, patch_calculate_cohort, patch_capture
    ):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        private = Cohort.objects.create(
            team=self.team,
            name="Private cohort",
            deleted=True,
            created_by=self._create_user("cohort-owner@example.com"),
        )
        create_access_control(
            team_id=self.team.id,
            resource="cohort",
            resource_id=str(private.pk),
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )
        filters = {
            "properties": {
                "type": "AND",
                "values": [{"type": "AND", "values": [{"type": "cohort", "key": "id", "value": private.pk}]}],
            }
        }
        cohort_a = Cohort.objects.create(team=self.team, name="cohort A", filters=filters, created_by=self.user)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_a.pk}",
            data={"name": "cohort A, renamed", "filters": filters},
            format="json",
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(
            response.json()["detail"],
            f"Cohort with id {private.pk} has been deleted. Choose another cohort or remove this criterion.",
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_flag_lock_error_hides_name_of_cohort_the_member_cannot_view(self, patch_calculate_cohort, patch_capture):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        private = Cohort.objects.create(
            team=self.team,
            name="Private cohort",
            filters={"properties": {"type": "AND", "values": [{"type": "AND", "values": [_PAGEVIEW_CRITERION]}]}},
            created_by=self._create_user("cohort-owner@example.com"),
        )
        create_access_control(
            team_id=self.team.id,
            resource="cohort",
            resource_id=str(private.pk),
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )
        cohort_a = Cohort.objects.create(team=self.team, name="cohort A", created_by=self.user)
        FeatureFlag.objects.create(
            team=self.team,
            key="cohort-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_a.pk, "type": "cohort"}]}]},
        )
        filters = {
            "properties": {
                "type": "AND",
                "values": [{"type": "AND", "values": [{"type": "cohort", "key": "id", "value": private.pk}]}],
            }
        }

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_a.pk}", data={"filters": filters}, format="json"
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn(f"It includes cohort with id {private.pk}, which has event criteria", response.json()["detail"])

    @parameterized.expand(
        [
            ("soft_delete_with_full_payload", False, lambda c: {"name": c.name, "filters": c.filters, "deleted": True}),
            ("name_only_update", False, lambda c: {"name": "cohort A, renamed"}),
            (
                "static_cohort_rename_with_preserved_criteria",
                True,
                lambda c: {"name": "cohort A, renamed", "is_static": True, "filters": c.filters},
            ),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_saving_a_cohort_with_a_stored_deleted_reference_without_writing_live_criteria_succeeds(
        self, _name, is_static, build_payload, patch_calculate_cohort, patch_capture
    ):
        retired = Cohort.objects.create(team=self.team, name="Retired cohort", deleted=True)
        filters = CohortFilters.model_validate(
            {
                "properties": {
                    "type": "AND",
                    "values": [{"type": "AND", "values": [{"type": "cohort", "key": "id", "value": retired.pk}]}],
                }
            },
            context={"team": self.team},
        ).model_dump(exclude_none=True)
        cohort_a = Cohort.objects.create(team=self.team, name="cohort A", filters=filters, is_static=is_static)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_a.pk}", data=build_payload(cohort_a)
        )

        self.assertEqual(response.status_code, 200, response.content)

    def _create_calculated_cohort_matching_p1_and_p2(self) -> int:
        _create_person(
            distinct_ids=["p1"],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp=datetime.now() - timedelta(hours=12),
        )

        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p2",
            timestamp=datetime.now() - timedelta(hours=12),
        )

        _create_person(
            distinct_ids=["p3"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p3",
            timestamp=datetime.now() - timedelta(days=12),
        )

        flush_persons_and_events()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort A",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$some_prop",
                                "value": "something",
                                "type": "person",
                                "operator": "exact",
                            },
                            {
                                "key": "$pageview",
                                "event_type": "events",
                                "time_value": 1,
                                "time_interval": "day",
                                "value": "performed_event",
                                "type": "behavioral",
                            },
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        cohort_id = response.json()["id"]
        self.assertFalse(Cohort.objects.get(pk=cohort_id).is_calculating)
        return cohort_id

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    def test_creating_update_and_calculating_with_new_cohort_filters(self, patch_capture, patch_on_commit):
        cohort_id = self._create_calculated_cohort_matching_p1_and_p2()

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/persons/?cohort={cohort_id}")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(2, len(response.json()["results"]))

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    def test_calculating_with_new_cohort_event_filters(self, patch_capture, patch_on_commit):
        _create_person(
            distinct_ids=["p1"],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            properties={"$filter_prop": "something"},
            timestamp=datetime.now() - timedelta(hours=12),
        )

        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p2",
            properties={"$filter_prop": "something2"},
            timestamp=datetime.now() - timedelta(hours=12),
        )

        _create_person(
            distinct_ids=["p3"],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p3",
            properties={"$filter_prop": "something2"},
            timestamp=datetime.now() - timedelta(days=12),
        )

        flush_persons_and_events()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort A",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "OR",
                                "values": [
                                    {
                                        "key": "$pageview",
                                        "event_type": "events",
                                        "time_value": 1,
                                        "time_interval": "day",
                                        "value": "performed_event",
                                        "type": "behavioral",
                                        "negation": False,
                                        "event_filters": [
                                            {
                                                "key": "$filter_prop",
                                                "value": "something",
                                                "operator": "exact",
                                                "type": "event",
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        cohort_id = response.json()["id"]

        while response.json()["is_calculating"]:
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}")

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/persons/?cohort={cohort_id}")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(1, len(response.json()["results"]))

    @patch("posthog.api.cohort.report_user_action")
    def test_creating_update_and_calculating_with_new_cohort_query(self, patch_capture):
        _create_person(
            distinct_ids=["p1"],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp=datetime.now() - timedelta(hours=12),
        )

        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p2",
            timestamp=datetime.now() - timedelta(hours=12),
        )

        flush_persons_and_events()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort A",
                "is_static": True,
                "query": {
                    "kind": "ActorsQuery",
                    "properties": [
                        {
                            "key": "$some_prop",
                            "value": "something",
                            "type": "person",
                            "operator": PropertyOperator.EXACT,
                        }
                    ],
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        cohort_id = response.json()["id"]

        while response.json()["is_calculating"]:
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}")

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/persons/?cohort={cohort_id}")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(1, len(response.json()["results"]))

    @patch("posthog.api.cohort.report_user_action")
    def test_creating_update_and_calculating_with_new_cohort_query_dynamic_error(self, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort A",
                "query": {
                    "kind": "ActorsQuery",
                    "properties": [
                        {
                            "key": "$some_prop",
                            "value": "something",
                            "type": "person",
                            "operator": PropertyOperator.EXACT,
                        }
                    ],
                },
            },
        )
        self.assertEqual(response.status_code, 400, response.content)

    @patch("posthog.api.cohort.report_user_action")
    def test_creating_with_query_and_fields(self, patch_capture):
        _create_person(
            distinct_ids=["p1"],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_person(
            distinct_ids=["p3"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_person(distinct_ids=["p4"], team_id=self.team.pk, properties={})
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p4",
            timestamp=datetime.now(),
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p4",
            timestamp=datetime.now(),
        )
        flush_persons_and_events()

        def _calc(query: str) -> int:
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts",
                data={
                    "name": "cohort A",
                    "is_static": True,
                    "query": {
                        "kind": "HogQLQuery",
                        "query": query,
                    },
                },
            )
            cohort_id = response.json()["id"]
            while response.json()["is_calculating"]:
                response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}")
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/persons/?cohort={cohort_id}")
            return len(response.json()["results"])

        # works with "actor_id"
        self.assertEqual(
            2,
            _calc("select id as actor_id from persons where properties.$some_prop='not it'"),
        )

        # works with "person_id"
        self.assertEqual(
            2,
            _calc("select id as person_id from persons where properties.$some_prop='not it'"),
        )

        # works with "id"
        self.assertEqual(2, _calc("select id from persons where properties.$some_prop='not it'"))

        # only "p4" had events
        self.assertEqual(1, _calc("select person_id from events"))

        # works with selecting anything from persons and events
        self.assertEqual(4, _calc("select 1 from persons"))
        self.assertEqual(1, _calc("select 1 from events"))

        # raises on all other cases
        query_post_response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort A",
                "is_static": True,
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select 1 from groups",
                },
            },
        )
        query_get_response = self.client.get(
            f"/api/projects/{self.team.id}/cohorts/{query_post_response.json()['id']}/"
        )

        self.assertEqual(query_post_response.status_code, 201)
        self.assertEqual(query_get_response.status_code, 200)
        self.assertEqual(
            query_get_response.json()["errors_calculating"], 1
        )  # Should be because selecting from groups is not allowed

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_with_is_set_filter_missing_value(self, patch_capture, patch_on_commit):
        # regression test: Removing `value` was silently failing

        _create_person(
            distinct_ids=["p1"],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_person(
            distinct_ids=["p3"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_person(distinct_ids=["p4"], team_id=self.team.pk, properties={})
        flush_persons_and_events()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort A",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$some_prop",
                                "type": "person",
                                "operator": "is_set",
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        cohort_id = response.json()["id"]

        while response.json()["is_calculating"]:
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}")

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/persons/?cohort={cohort_id}")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(3, len(response.json()["results"]))

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_creating_update_and_calculating_ignore_bad_filters(self, patch_calculate_cohort, patch_capture):
        self.team.app_urls = ["http://somewebsite.com"]
        self.team.save()
        create_person(team=self.team, properties={"team_id": 5})
        create_person(team=self.team, properties={"team_id": 6})

        # Make sure the endpoint works with and without the trailing slash
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "whatever", "groups": [{"properties": {"team_id": 5}}]},
        )

        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{response.json()['id']}",
            data={
                "name": "whatever",
                "filters": "[Slkasd=lkxcn]",
                "groups": [{"properties": {"team_id": 5}}],
            },
        )

        self.assertEqual(update_response.status_code, 400, response.content)
        self.assertLessEqual(
            {
                "detail": "Must contain a 'properties' key with type and values",
                "type": "validation_error",
            }.items(),
            update_response.json().items(),
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_hard_delete_is_forbidden(self, patch_calculate_cohort, patch_capture):
        response_a = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "cohort A", "groups": [{"properties": {"team_id": 5}}]},
        )

        response = self.client.delete(f"/api/projects/{self.team.id}/cohorts/{response_a.json()['id']}")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_update_cohort_used_in_flags(self, patch_calculate_cohort, patch_capture):
        self.team.app_urls = ["http://somewebsite.com"]
        self.team.save()

        # Make sure the endpoint works with and without the trailing slash
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort A",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$some_prop",
                                "value": "something",
                                "type": "person",
                                "operator": "exact",
                            },
                        ],
                    }
                },
            },
        )

        cohort_pk = response.json()["id"]

        second_cohort_pk = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort XX",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "event_type": "events",
                                "time_value": 1,
                                "time_interval": "day",
                                "value": "performed_event",
                                "type": "behavioral",
                            },
                        ],
                    }
                },
            },
        ).json()["id"]

        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_pk, "type": "cohort"}]}]},
            name="This is a cohort-based flag",
            key="cohort-flag",
            created_by=self.user,
        )

        behavioral_body = {
            "name": "cohort A",
            "filters": {
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "key": "$some_prop",
                            "value": "something",
                            "type": "person",
                            "operator": "exact",
                        },
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 1,
                            "time_interval": "day",
                            "value": "performed_event",
                            "type": "behavioral",
                        },
                    ],
                }
            },
        }
        for send in (self.client.patch, self.client.put):
            response = send(f"/api/projects/{self.team.id}/cohorts/{cohort_pk}", data=behavioral_body)
            self.assertEqual(response.status_code, 400)
            self.assertLessEqual(
                {
                    "type": "validation_error",
                    "code": "behavioral_cohort_found",
                    "detail": "This cohort is used in 1 active feature flag(s): This is a cohort-based flag. "
                    "Its criteria include events, so they can't change while these flags use it. "
                    "Remove this cohort, or the cohort that includes it, from these flags, then save again. You can add it back once feature flags can target it.",
                    "attr": "filters",
                }.items(),
                response.json().items(),
            )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_pk}",
            data={
                "name": "cohort C",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$some_prop",
                                "value": "something",
                                "type": "person",
                                "operator": "exact",
                            },
                            {
                                "key": "id",
                                "value": second_cohort_pk,
                                "type": "cohort",
                            },
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "This cohort is used in 1 active feature flag(s): This is a cohort-based flag. "
                f"It includes cohort 'cohort XX' (ID {second_cohort_pk}), which has event criteria, so this cohort's criteria can't change while these flags use it. "
                "Remove this cohort, or the cohort that includes it, from these flags, then save again. You can add it back once feature flags can target it.",
                "attr": "filters",
            }.items(),
            response.json().items(),
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_update_cohort_used_in_flags_names_only_the_flags_the_member_can_view(
        self, patch_calculate_cohort: MagicMock, patch_capture: MagicMock
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        cohort = Cohort.objects.create(
            team=self.team,
            name="cohort A",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"key": "$some_prop", "value": "something", "type": "person", "operator": "exact"}],
                }
            },
        )
        flag_filters = {"groups": [{"properties": [{"key": "id", "value": cohort.pk, "type": "cohort"}]}]}
        FeatureFlag.objects.create(
            team=self.team, filters=flag_filters, name="Visible flag", key="a-visible-flag", created_by=self.user
        )
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project, name="Staging")
        flag_owner = self._create_user("flag-owner@example.com")
        for team, key in ((self.team, "b-hidden-flag"), (sibling_team, "c-hidden-sibling-flag")):
            hidden_flag = FeatureFlag.objects.create(
                team=team, filters=flag_filters, name=key, key=key, created_by=flag_owner
            )
            AccessControl.objects.create(
                team=team,
                resource="feature_flag",
                resource_id=str(hidden_flag.id),
                access_level="none",
                organization_member=self.organization_membership,
            )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "event_type": "events",
                                "time_value": 1,
                                "time_interval": "day",
                                "value": "performed_event",
                                "type": "behavioral",
                            }
                        ],
                    }
                }
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(
            response.json()["detail"],
            "This cohort is used in 3 active feature flag(s): Visible flag and 2 more. "
            "Its criteria include events, so they can't change while these flags use it. "
            "Remove this cohort, or the cohort that includes it, from these flags, then save again. "
            "You can add it back once feature flags can target it.",
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_update_cohort_used_in_flags_allows_static_snapshot_cohort_that_preserves_behavioral_filters(
        self, patch_calculate_cohort, patch_capture
    ) -> None:
        def cohort_filter(cohort_id: int) -> dict[str, Any]:
            return {"key": "id", "value": cohort_id, "type": "cohort"}

        def filters_for(prop: dict[str, Any]) -> dict[str, Any]:
            return {"properties": {"type": "OR", "values": [prop]}}

        behavioral_filter = {
            "event_type": "events",
            "explicit_datetime": "-14d",
            "key": "$pageview",
            "value": "performed_event_first_time",
            "type": "behavioral",
        }

        cohort = Cohort.objects.create(
            team=self.team,
            name="cohort A",
            filters=filters_for({"key": "$some_prop", "value": "something", "type": "person", "operator": "exact"}),
        )
        static_snapshot_cohort = Cohort.objects.create(
            team=self.team,
            name="static snapshot cohort",
            is_static=True,
            filters=filters_for(behavioral_filter),
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [cohort_filter(cohort.pk)]}]},
            name="This is a cohort-based flag",
            key="cohort-flag",
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={"name": "cohort A", "filters": filters_for(cohort_filter(static_snapshot_cohort.pk))},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_update_cohort_used_in_flags_allows_cohort_depending_on_static_snapshot_cohort(
        self, patch_calculate_cohort, patch_capture
    ) -> None:
        def cohort_filter(cohort_id: int) -> dict[str, Any]:
            return {"key": "id", "value": cohort_id, "type": "cohort"}

        def filters_for(prop: dict[str, Any]) -> dict[str, Any]:
            return {"properties": {"type": "OR", "values": [prop]}}

        behavioral_filter = {
            "event_type": "events",
            "explicit_datetime": "-14d",
            "key": "$pageview",
            "value": "performed_event_first_time",
            "type": "behavioral",
        }

        cohort = Cohort.objects.create(
            team=self.team,
            name="cohort A",
            filters=filters_for({"key": "$some_prop", "value": "something", "type": "person", "operator": "exact"}),
        )
        behavioral_cohort = Cohort.objects.create(
            team=self.team, name="behavioral cohort", filters=filters_for(behavioral_filter)
        )
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="static cohort",
            is_static=True,
            filters=filters_for(cohort_filter(behavioral_cohort.pk)),
        )
        nested_cohort = Cohort.objects.create(
            team=self.team,
            name="nested cohort",
            filters=filters_for(cohort_filter(static_cohort.pk)),
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [cohort_filter(cohort.pk)]}]},
            name="This is a cohort-based flag",
            key="cohort-flag",
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={"name": "cohort A", "filters": filters_for(cohort_filter(nested_cohort.pk))},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_update_cohort_behind_static_snapshot_used_in_flag_allows_behavioral_filters(
        self, patch_calculate_cohort, patch_capture
    ) -> None:
        def cohort_filter(cohort_id: int) -> dict[str, Any]:
            return {"key": "id", "value": cohort_id, "type": "cohort"}

        def filters_for(prop: dict[str, Any]) -> dict[str, Any]:
            return {"properties": {"type": "OR", "values": [prop]}}

        source_cohort = Cohort.objects.create(
            team=self.team,
            name="source cohort",
            filters=filters_for({"key": "$some_prop", "value": "something", "type": "person", "operator": "exact"}),
        )
        static_snapshot_cohort = Cohort.objects.create(
            team=self.team,
            name="static snapshot cohort",
            is_static=True,
            filters=filters_for(cohort_filter(source_cohort.pk)),
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [cohort_filter(static_snapshot_cohort.pk)]}]},
            name="This is a static cohort-based flag",
            key="static-cohort-flag",
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{source_cohort.pk}",
            data={
                "name": "source cohort",
                "filters": filters_for(
                    {
                        "event_type": "events",
                        "explicit_datetime": "-14d",
                        "key": "$pageview",
                        "value": "performed_event_first_time",
                        "type": "behavioral",
                    }
                ),
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_update_static_cohort_used_in_flag_preserves_behavioral_filters(
        self, patch_calculate_cohort, patch_capture
    ) -> None:
        def cohort_filter(cohort_id: int) -> dict[str, Any]:
            return {"key": "id", "value": cohort_id, "type": "cohort"}

        def filters_for(prop: dict[str, Any]) -> dict[str, Any]:
            return {"properties": {"type": "OR", "values": [prop]}}

        behavioral_filter = {
            "event_type": "events",
            "explicit_datetime": "-14d",
            "key": "$pageview",
            "value": "performed_event_first_time",
            "type": "behavioral",
        }
        static_filters = CohortFilters.model_validate(
            filters_for(behavioral_filter), context={"team": self.team}
        ).model_dump(exclude_none=True)
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="static cohort",
            is_static=True,
            filters=static_filters,
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [cohort_filter(static_cohort.pk)]}]},
            name="This is a static cohort-based flag",
            key="static-cohort-flag",
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.pk}",
            data={
                "name": "renamed static cohort",
                "filters": static_filters,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    @parameterized.expand(
        [
            ("holding_legacy_single_element_list", "icontains", "@example.com"),
            ("with_is_set_filter_without_value_key", "is_set", None),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_rename_static_cohort_with_unchanged_criteria(
        self, _name: str, operator: str, value: str | None, patch_calculate_cohort, patch_capture
    ) -> None:
        person_filter = {"key": "email", "type": "person", "operator": operator, "value": value}
        stored_filters = CohortFilters.model_validate(
            {"properties": {"type": "OR", "values": [person_filter]}}, context={"team": self.team}
        ).model_dump(exclude_none=True)
        if value is not None:
            # A row written before the unwrap shipped. HogQL builds the same bytecode either way.
            stored_filters["properties"]["values"][0]["value"] = [value]
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="static cohort",
            is_static=True,
            filters=stored_filters,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.pk}",
            data={
                "name": "renamed static cohort",
                "filters": stored_filters,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        static_cohort.refresh_from_db()
        self.assertEqual(static_cohort.name, "renamed static cohort")
        assert static_cohort.filters is not None
        # The save also repairs a legacy list in place: the persisted value is the unwrapped scalar.
        self.assertEqual(static_cohort.filters["properties"]["values"][0].get("value"), value)

    @parameterized.expand(
        [
            ("with_filters", True, "patch"),
            ("without_filters", False, "patch"),
            ("without_filters_put", False, "put"),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_update_static_cohort_used_in_flag_rejects_static_to_dynamic_behavioral_filters(
        self, _name: str, include_filters: bool, method: str, patch_calculate_cohort, patch_capture
    ) -> None:
        def cohort_filter(cohort_id: int) -> dict[str, Any]:
            return {"key": "id", "value": cohort_id, "type": "cohort"}

        def filters_for(prop: dict[str, Any]) -> dict[str, Any]:
            return {"properties": {"type": "OR", "values": [prop]}}

        behavioral_filter = {
            "event_type": "events",
            "explicit_datetime": "-14d",
            "key": "$pageview",
            "value": "performed_event_first_time",
            "type": "behavioral",
        }
        static_filters = CohortFilters.model_validate(
            filters_for(behavioral_filter), context={"team": self.team}
        ).model_dump(exclude_none=True)
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="static cohort",
            is_static=True,
            filters=static_filters,
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [cohort_filter(static_cohort.pk)]}]},
            name="This is a static cohort-based flag",
            key="static-cohort-flag",
            created_by=self.user,
        )

        data = {
            "name": "static cohort",
            "is_static": False,
        }
        if include_filters:
            data["filters"] = static_filters

        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.pk}",
            data=data,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "This cohort is used in 1 active feature flag(s): This is a static cohort-based flag. "
                "Its criteria include events, so they can't change while these flags use it. "
                "Remove this cohort, or the cohort that includes it, from these flags, then save again. You can add it back once feature flags can target it.",
                "attr": "filters" if include_filters else None,
            }.items(),
            response.json().items(),
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_update_static_cohort_used_in_flag_rejects_static_to_dynamic_behavioral_groups(
        self, patch_calculate_cohort, patch_capture
    ) -> None:
        def cohort_filter(cohort_id: int) -> dict[str, Any]:
            return {"key": "id", "value": cohort_id, "type": "cohort"}

        behavioral_filter = {
            "event_type": "events",
            "explicit_datetime": "-14d",
            "key": "$pageview",
            "value": "performed_event_first_time",
            "type": "behavioral",
        }
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="static cohort",
            is_static=True,
            groups=[{"properties": [behavioral_filter]}],
        )
        self.assertIsNone(static_cohort.filters)
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [cohort_filter(static_cohort.pk)]}]},
            name="This is a static cohort-based flag",
            key="static-cohort-flag",
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.pk}",
            data={
                "name": "static cohort",
                "is_static": False,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "This cohort is used in 1 active feature flag(s): This is a static cohort-based flag. "
                "Its criteria include events, so they can't change while these flags use it. "
                "Remove this cohort, or the cohort that includes it, from these flags, then save again. You can add it back once feature flags can target it.",
                "attr": None,
            }.items(),
            response.json().items(),
        )

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    def test_duplicating_dynamic_cohort_as_static(self, patch_on_commit):
        cohort_id = self._create_calculated_cohort_matching_p1_and_p2()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            data={
                "is_static": True,
                "name": "cohort A (static copy)",
                "query": {
                    "kind": "HogQLQuery",
                    "query": f"SELECT person_id FROM cohort_people WHERE cohort_id = {cohort_id}",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        new_cohort_id = response.json()["id"]
        new_cohort = Cohort.objects.get(pk=new_cohort_id)
        self.assertEqual(new_cohort.is_static, True)
        self.assertEqual(new_cohort.name, "cohort A (static copy)")
        self.assertEqual(new_cohort.is_calculating, False)
        self.assertEqual(new_cohort.errors_calculating, 0)
        self.assertEqual(new_cohort.count, 2)

    def test_duplicating_static_cohort_as_static(self):
        p1 = _create_person(distinct_ids=["p1"], team_id=self.team.pk)
        p2 = _create_person(distinct_ids=["p2"], team_id=self.team.pk)

        flush_persons_and_events()

        # Create static cohort
        cohort = Cohort.objects.create(
            team=self.team,
            name="static cohort A",
            is_static=True,
        )
        cohort.insert_users_list_by_uuid([str(p1.uuid), str(p2.uuid)], team_id=self.team.pk)

        # Verify original cohort has people
        cohort.refresh_from_db()
        self.assertEqual(cohort.count, 2, "Original cohort should have 2 people")

        # Duplicate static cohort as static
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            data={
                "is_static": True,
                "name": f"{cohort.name} (static copy)",
                "query": {
                    "kind": "HogQLQuery",
                    "query": f"SELECT person_id FROM static_cohort_people WHERE cohort_id = {cohort.id}",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        new_cohort_id = response.json()["id"]
        new_cohort = Cohort.objects.get(pk=new_cohort_id)

        # Verify the duplicated cohort
        self.assertEqual(new_cohort.name, "static cohort A (static copy)")
        self.assertEqual(new_cohort.is_static, True)
        new_cohort.refresh_from_db()
        self.assertEqual(new_cohort.count, 2)

    def test_duplicating_dynamic_cohort_as_dynamic(self):
        _create_person(
            distinct_ids=["p1"],
            team_id=self.team.pk,
            properties={"$some_prop": "something"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp=datetime.now() - timedelta(hours=12),
        )

        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p2",
            timestamp=datetime.now() - timedelta(hours=12),
        )

        _create_person(
            distinct_ids=["p3"],
            team_id=self.team.pk,
            properties={"$some_prop": "not it"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p3",
            timestamp=datetime.now() - timedelta(days=12),
        )

        flush_persons_and_events()

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort A",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "OR",
                                "values": [
                                    {
                                        "key": "$initial_geoip_subdivision_1_name",
                                        "type": "person",
                                        "value": "New South Wales",
                                        "negation": False,
                                        "operator": "exact",
                                    },
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "@byda.com.au",
                                        "negation": False,
                                        "operator": "exact",
                                    },
                                ],
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        cohort_id = response.json()["id"]

        payload = {
            "id": cohort_id,
            "name": "cohort A (dynamic copy)",
            "description": "",
            "groups": [],
            "query": None,
            "is_calculating": False,
            "is_static": False,
            "errors_calculating": 0,
            "experiment_set": [],
            "count": 2,
            "deleted": False,
            "filters": {
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "key": "$initial_geoip_subdivision_1_name",
                                    "type": "person",
                                    "value": "New South Wales",
                                    "negation": False,
                                    "operator": "exact",
                                },
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": "@byda.com.au",
                                    "negation": False,
                                    "operator": "exact",
                                },
                            ],
                        }
                    ],
                }
            },
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data=payload,
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.json())
        cohort_data = response.json()
        self.assertIsNotNone(cohort_data.get("id"))

        new_cohort_id = response.json()["id"]
        new_cohort = Cohort.objects.get(pk=new_cohort_id)
        self.assertEqual(new_cohort.is_static, False)
        self.assertEqual(new_cohort.name, "cohort A (dynamic copy)")

    def test_deletion_of_cohort_cancels_async_deletion(self):
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            name="cohort1",
        )

        self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={
                "deleted": True,
            },
        )

        self.assertEqual(len(AsyncDeletion.objects.all()), 1)

        self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={
                "deleted": False,
            },
        )

        self.assertEqual(len(AsyncDeletion.objects.all()), 0)

    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_missing_operator(self, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort missing operator",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "some_prop",
                                "value": "some_value",
                                "type": "person",
                                # Missing operator
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"],
            "Missing required keys for person filter: operator",
        )

    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_missing_value(self, patch_capture):
        self.maxDiff = None
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort missing value",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "some_prop",
                                "type": "person",
                                "operator": "exact",
                                # Missing value
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Missing required keys for person filter: value")

    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_behavioral_filter(self, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort behavioral",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                # Missing event_type
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"],
            "Missing required keys for behavioral filter: event_type",
        )

    @parameterized.expand(
        [
            ("non_list_values", {"properties": {"type": "OR", "values": 5}}),
            ("non_object_filters", [1]),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_create_static_cohort_with_malformed_filters_is_a_validation_error(self, _name, filters, patch_capture):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.READ_FLAG_EVALUATIONS)

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts", data={"name": "static", "is_static": True, "filters": filters}
        )

        self.assertEqual(response.status_code, 400, response.json())

    def _set_flag_evaluations_mode(self, mode: FlagEvaluationsMode) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization, defaults={"flag_evaluations_mode": mode}
        )

    @parameterized.expand(
        [
            (
                "event",
                [_FLAG_CALLED_CRITERION],
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                None,
            ),
            (
                "multiple_times",
                [
                    {
                        **_FLAG_CALLED_CRITERION,
                        "value": "performed_event_multiple",
                        "operator": "gte",
                        "operator_value": 2,
                    }
                ],
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                None,
            ),
            (
                "did_not_complete_event",
                [_PAGEVIEW_CRITERION, {**_FLAG_CALLED_CRITERION, "negation": True}],
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                None,
            ),
            (
                "multiple_times_without_flag_key",
                [
                    {
                        **_FLAG_CALLED_ANY_FLAG_CRITERION,
                        "value": "performed_event_multiple",
                        "operator": "gte",
                        "operator_value": 2,
                    }
                ],
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                # The native JSON events table reads every flag call through the union, which needs no flag key.
                {False: _FLAG_CALL_KEY_REFUSAL, True: None},
            ),
            (
                "any_flag_in_flag_evaluations_only_mode",
                [_FLAG_CALLED_ANY_FLAG_CRITERION],
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                None,
            ),
            (
                "sequence_event",
                [
                    {
                        "key": "$pageview",
                        "type": "behavioral",
                        "value": "performed_event_sequence",
                        "event_type": "events",
                        "time_value": 30,
                        "time_interval": "day",
                        "seq_event": "$feature_flag_called",
                        "seq_event_type": "events",
                        "seq_time_value": 1,
                        "seq_time_interval": "day",
                    }
                ],
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                _FLAG_CALL_TYPE_REFUSAL,
            ),
            (
                "multiple_times_zero",
                [_FLAG_CALLED_MULTIPLE_TIMES_ZERO_CRITERION],
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                _FLAG_CALL_COMPILE_REFUSAL,
            ),
            (
                "hogql_filter",
                [_FLAG_CALLED_UNRESOLVABLE_CRITERION],
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                _FLAG_CALL_FILTER_REFUSAL,
            ),
            (
                "hogql_filter_on_another_criterion",
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_WITH_HOGQL_FILTER_CRITERION],
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                None,
            ),
            (
                "malformed_hogql_filter_on_another_criterion",
                [
                    _FLAG_CALLED_CRITERION,
                    _pageview_with_hogql_filter("properties.x = ("),
                ],
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                _FLAG_CALL_SQL_EXPRESSION_REFUSAL,
            ),
            (
                "unresolvable_flag_calls_in_another_criterion_in_flag_evaluations_only_mode",
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_WITH_UNRESOLVABLE_FLAG_CALLS_CRITERION],
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                _FLAG_CALL_SQL_EXPRESSION_REFUSAL,
            ),
            (
                "unresolvable_flag_call_criterion_beside_hogql_filter",
                [_FLAG_CALLED_MULTIPLE_TIMES_ZERO_CRITERION, _PAGEVIEW_WITH_HOGQL_FILTER_CRITERION],
                FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                _FLAG_CALL_COMPILE_REFUSAL,
            ),
            (
                "date_filter_with_a_number",
                [
                    {
                        **_FLAG_CALLED_CRITERION,
                        "event_filters": [
                            _FLAG_KEY_FILTER,
                            {"key": "$sent_at", "type": "event", "operator": "is_date_after", "value": 123},
                        ],
                    }
                ],
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                _FLAG_CALL_COMPILE_REFUSAL,
            ),
            (
                "events_mode",
                [_FLAG_CALLED_ANY_FLAG_CRITERION],
                FlagEvaluationsMode.EVENTS,
                None,
            ),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_create_cohort_with_criterion_on_hidden_event(self, _name, criteria, mode, expected_refusal, patch_capture):
        self._set_flag_evaluations_mode(mode)
        if isinstance(expected_refusal, dict):
            expected_refusal = expected_refusal[use_new_events_schema(self.team.id)]

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "flag callers",
                # A cohort that filters out test accounts is a batch cohort.
                # The realtime block refuses only realtime cohorts.
                "filters": {"properties": {"type": "OR", "values": criteria}, "filterTestAccounts": True},
            },
        )

        created = Cohort.objects.filter(team=self.team, name="flag callers").exists()
        if expected_refusal is None:
            self.assertEqual(response.status_code, 201, response.json())
            self.assertTrue(created)
        else:
            self.assertEqual(response.status_code, 400, response.json())
            self.assertFalse(created)
            self.assertEqual(response.json()["code"], "hidden_event")
            self.assertIn(expected_refusal, response.json()["detail"])

    @patch("posthog.api.cohort.report_user_action")
    def test_create_cohort_with_legacy_group_on_hidden_event(self, patch_capture):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.READ_FLAG_EVALUATIONS)

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "flag callers", "groups": [{"event_id": "$feature_flag_called", "days": 30}]},
        )

        if use_new_events_schema(self.team.id):
            # The native JSON events table reads every flag call through the union, which needs no flag key.
            self.assertEqual(response.status_code, 201, response.json())
        else:
            self.assertEqual(response.status_code, 400, response.json())
            self.assertIn(_FLAG_CALL_KEY_REFUSAL, response.json()["detail"])

    @parameterized.expand(
        [
            (
                "adds_within_retention",
                [_PAGEVIEW_CRITERION],
                [_PAGEVIEW_CRITERION, _FLAG_CALLED_CRITERION],
                None,
            ),
            (
                "adds_past_retention",
                [_PAGEVIEW_CRITERION],
                [_PAGEVIEW_CRITERION, _FLAG_CALLED_PAST_RETENTION_CRITERION],
                _FLAG_CALL_WINDOW_REFUSAL,
            ),
            (
                "adds_second_past_retention",
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                [_FLAG_CALLED_PAST_RETENTION_CRITERION, _FLAG_CALLED_PAST_RETENTION_CRITERION],
                _FLAG_CALL_WINDOW_REFUSAL,
            ),
            (
                "widens_past_retention",
                [_FLAG_CALLED_CRITERION],
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                _FLAG_CALL_WINDOW_REFUSAL,
            ),
            (
                "drops_flag_key",
                [_FLAG_CALLED_CRITERION],
                [_FLAG_CALLED_ANY_FLAG_CRITERION],
                {False: _FLAG_CALL_KEY_REFUSAL, True: None},
            ),
            (
                "adds_beside_unresolvable",
                [_FLAG_CALLED_UNRESOLVABLE_CRITERION],
                [_FLAG_CALLED_UNRESOLVABLE_CRITERION, _FLAG_CALLED_CRITERION],
                {False: _FLAG_CALL_KEY_REFUSAL, True: None},
            ),
            (
                "adds_unresolvable_flag_calls_in_another_criterion",
                [_FLAG_CALLED_CRITERION],
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_WITH_UNRESOLVABLE_FLAG_CALLS_CRITERION],
                _FLAG_CALL_SQL_EXPRESSION_REFUSAL,
            ),
            (
                "keeps_unresolvable_flag_calls_in_another_criterion",
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_WITH_UNRESOLVABLE_FLAG_CALLS_CRITERION],
                [{**_FLAG_CALLED_CRITERION, "time_value": 7}, _PAGEVIEW_WITH_UNRESOLVABLE_FLAG_CALLS_CRITERION],
                None,
            ),
            param(
                "edits_hogql_filter_beside_uncompilable_flag_call_criterion",
                [_FLAG_CALLED_UNRESOLVABLE_CRITERION, _PAGEVIEW_WITH_HOGQL_FILTER_CRITERION],
                [
                    _FLAG_CALLED_UNRESOLVABLE_CRITERION,
                    _pageview_with_hogql_filter("properties.plan = 'free'"),
                ],
                None,
                mode=FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
            ),
            param(
                "adds_criterion_that_breaks_the_compile",
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_WITH_HOGQL_FILTER_CRITERION],
                [
                    _FLAG_CALLED_CRITERION,
                    _PAGEVIEW_WITH_HOGQL_FILTER_CRITERION,
                    _FLAG_CALLED_MULTIPLE_TIMES_ZERO_CRITERION,
                ],
                _FLAG_CALL_COMPILE_REFUSAL,
                mode=FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
            ),
            (
                "edits_any_flag",
                [_FLAG_CALLED_ANY_FLAG_CRITERION],
                [{**_FLAG_CALLED_ANY_FLAG_CRITERION, "time_value": 7}],
                None,
            ),
            (
                "edits_past_retention",
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                [{**_FLAG_CALLED_PAST_RETENTION_CRITERION, "time_value": 120}],
                None,
            ),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_update_cohort_criteria_on_hidden_event(
        self,
        _name,
        stored_criteria,
        criteria,
        expected_refusal,
        patch_capture,
        mode=FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
    ):
        self._set_flag_evaluations_mode(mode)
        if isinstance(expected_refusal, dict):
            expected_refusal = expected_refusal[use_new_events_schema(self.team.id)]
        # A cohort that filters out test accounts is a batch cohort.
        # The realtime block refuses only realtime cohorts.
        cohort = Cohort.objects.create(
            team=self.team,
            name="flag callers",
            filters={"properties": {"type": "OR", "values": stored_criteria}, "filterTestAccounts": True},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            data={
                "name": "flag callers renamed",
                "filters": {"properties": {"type": "OR", "values": criteria}, "filterTestAccounts": True},
            },
        )

        cohort.refresh_from_db()
        if expected_refusal is None:
            self.assertEqual(response.status_code, 200, response.json())
            self.assertEqual(cohort.name, "flag callers renamed")
            self.assertEqual(
                [(value["key"], value["time_value"]) for value in cohort.filters["properties"]["values"]],
                [(criterion["key"], criterion["time_value"]) for criterion in criteria],
            )
        else:
            self.assertEqual(response.status_code, 400, response.json())
            self.assertEqual(response.json()["code"], "hidden_event")
            self.assertIn(expected_refusal, response.json()["detail"])
            self.assertEqual(cohort.filters["properties"]["values"], stored_criteria)

    @parameterized.expand(
        [
            ("realtime", None, None, False, [_FLAG_CALLED_CRITERION], None),
            ("batch", None, None, True, [_FLAG_CALLED_CRITERION], None),
            ("becomes_realtime", True, [_FLAG_CALLED_CRITERION], False, [_FLAG_CALLED_CRITERION], None),
            ("stays_batch", True, [_FLAG_CALLED_CRITERION], True, [_FLAG_CALLED_CRITERION], None),
            (
                "realtime_keeps_stored_criterion",
                False,
                [_FLAG_CALLED_CRITERION],
                False,
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_CRITERION],
                None,
            ),
            (
                "realtime_edits_stored_criterion",
                False,
                [_FLAG_CALLED_CRITERION],
                False,
                [{**_FLAG_CALLED_CRITERION, "time_value": 7}],
                None,
            ),
            # Realtime stays off, so no backfill runs. Turning realtime on refuses the cohort.
            (
                "becomes_realtime_with_stored_criterion_past_retention",
                True,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                False,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                None,
            ),
            # The editor sends unchanged filters on every save. An unchanged filter queues no backfill.
            (
                "realtime_resaves_stored_criterion_past_retention",
                False,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                False,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                None,
            ),
            (
                "realtime_keeps_stored_criterion_past_retention",
                False,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                False,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION, _PAGEVIEW_CRITERION],
                _REALTIME_CRITERIA_REFUSAL,
            ),
            # A person-only edit queues no behavioral backfill, so it never reads the stored flag calls.
            (
                "realtime_adds_person_criterion_beside_stored_criterion_past_retention",
                False,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                False,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION, _PERSON_EMAIL_CRITERION],
                None,
            ),
            (
                "batch_keeps_stored_criterion_past_retention",
                True,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION],
                True,
                [_FLAG_CALLED_PAST_RETENTION_CRITERION, _PAGEVIEW_CRITERION],
                None,
            ),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_flag_call_criterion_on_realtime_and_batch_cohorts_in_flag_evaluations_only_mode(
        self,
        _name,
        stored_filter_test_accounts,
        stored_criteria,
        filter_test_accounts,
        criteria,
        expected_refusal,
        patch_capture,
    ):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        filters = {
            "properties": {"type": "OR", "values": criteria},
            "filterTestAccounts": filter_test_accounts,
        }

        if stored_filter_test_accounts is None:
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts", data={"name": "flag callers", "filters": filters}
            )
        else:
            # A cohort that filters test accounts can't be realtime.
            stored_realtime = not stored_filter_test_accounts
            cohort = Cohort.objects.create(
                team=self.team,
                name="flag callers",
                # A criterion stored without the validator has no negation key. It still needs the conditionHash
                # and bytecode that saved rows carry. The behavioral leaf hash skips a leaf without a conditionHash,
                # and the realtime catalog drops a leaf without bytecode.
                filters={
                    **self._hashed_filters(stored_criteria),
                    "filterTestAccounts": stored_filter_test_accounts,
                },
                cohort_type=CohortType.REALTIME if stored_realtime else None,
                realtime_enabled_at=timezone.now() if stored_realtime else None,
            )
            response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort.pk}", data={"filters": filters})

        if expected_refusal is None:
            self.assertIn(response.status_code, (200, 201), response.json())
            self.assertEqual(response.json()["cohort_type"] == "realtime", not filter_test_accounts)
        else:
            self.assertEqual(response.status_code, 400, response.json())
            self.assertEqual(response.json()["code"], "realtime_criteria_unsupported")
            self.assertIn(expected_refusal, response.json()["detail"])
            stored_filters = cohort.filters
            cohort.refresh_from_db()
            self.assertEqual(cohort.filters, stored_filters)

    def _hashed_filters(self, criteria: list[dict[str, Any]], group_type: str = "OR") -> dict[str, Any]:
        results = [generate_cohort_filter_bytecode(criterion, self.team) for criterion in criteria]
        return {
            "properties": {
                "type": group_type,
                "values": [
                    {**criterion, "conditionHash": result.condition_hash, "bytecode": result.bytecode}
                    for criterion, result in zip(criteria, results)
                ],
            }
        }

    @parameterized.expand(
        [
            ("unchanged", [_FLAG_CALLED_CRITERION], "OR", [_FLAG_CALLED_CRITERION], "OR"),
            (
                "adds_person_criterion",
                [_FLAG_CALLED_CRITERION],
                "OR",
                [_FLAG_CALLED_CRITERION, _PERSON_EMAIL_CRITERION],
                "OR",
            ),
            (
                "adds_behavioral_criterion",
                [_FLAG_CALLED_CRITERION],
                "OR",
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_CRITERION],
                "OR",
            ),
            (
                "edits_behavioral_window",
                [_FLAG_CALLED_CRITERION],
                "OR",
                [{**_FLAG_CALLED_CRITERION, "time_value": 7}],
                "OR",
            ),
            (
                "removes_behavioral_criterion",
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_CRITERION],
                "OR",
                [_FLAG_CALLED_CRITERION],
                "OR",
            ),
            (
                "changes_behavioral_composition",
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_CRITERION],
                "OR",
                [_FLAG_CALLED_CRITERION, _PAGEVIEW_CRITERION],
                "AND",
            ),
            # Only the person value moves, so only leaving the excluded negated root queues the behavioral run.
            (
                "leaves_a_negated_root_and_changes_the_person_value",
                [{**_FLAG_CALLED_CRITERION, "negation": True}, {**_PERSON_EMAIL_CRITERION, "negation": True}],
                "AND",
                [_FLAG_CALLED_CRITERION, {**_PERSON_EMAIL_CRITERION, "value": "other@example.com"}],
                "AND",
            ),
        ]
    )
    def test_criteria_edit_check_agrees_with_the_backfill_the_save_queues(
        self, _name, stored_criteria, stored_group_type, criteria, group_type
    ):
        # The refusal check in update() runs only when this predicate says the save queues a behavioral backfill.
        # A save that resets last_backfill_events_at queues one, so the two must agree on every edit.
        with override_settings(
            REALTIME_COHORT_TEAM_ALLOWLIST=str(self.team.pk), COHORT_BACKFILL_TRIGGER_TEAM_ALLOWLIST="none"
        ):
            created = Cohort.objects.create(
                team=self.team,
                name="flag callers",
                filters=self._hashed_filters(stored_criteria, stored_group_type),
                cohort_type=CohortType.REALTIME,
                realtime_enabled_at=timezone.now(),
                last_backfill_events_at=timezone.now(),
            )
            cohort = Cohort.objects.get(pk=created.pk)
            previous_filters = cohort.filters
            cohort.filters = self._hashed_filters(criteria, group_type)

            predicted = _criteria_edit_queues_behavioral_run(cohort, previous_filters)
            cohort.save()

        cohort.refresh_from_db()
        self.assertEqual(predicted, cohort.last_backfill_events_at is None)

    @parameterized.expand([("farthest_east", "Pacific/Kiritimati"), ("farthest_west", "Pacific/Pago_Pago")])
    @patch("posthog.api.cohort.report_user_action")
    def test_create_cohort_with_longest_flag_call_window_at_the_tightest_hour(self, _name, timezone, patch_capture):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        self.team.timezone = timezone
        self.team.save()
        criterion = {**_FLAG_CALLED_CRITERION, "time_value": FLAG_EVALUATIONS_COMPLETE_DAYS - 1}

        with time_machine.travel(datetime(2026, 10, 27, 0, 30, tzinfo=UTC), tick=False):
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts",
                data={
                    "name": "flag callers",
                    "filters": {"properties": {"type": "OR", "values": [criterion]}, "filterTestAccounts": True},
                },
            )

        self.assertEqual(response.status_code, 201, response.json())

    @patch("posthog.api.cohort.EVENTS_HIDDEN_IN_QUERY_BUILDERS", frozenset({"$feature_flag_called", "$other_hidden"}))
    @patch("posthog.api.cohort.report_user_action")
    def test_create_cohort_refuses_a_hidden_event_flag_evaluations_does_not_store(self, patch_capture):
        self._set_flag_evaluations_mode(FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        criterion = {**_FLAG_CALLED_CRITERION, "key": "$other_hidden"}

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "other", "filters": {"properties": {"type": "OR", "values": [criterion]}}},
        )

        self.assertEqual(response.status_code, 400, response.json())
        self.assertEqual(response.json()["code"], "hidden_event")
        self.assertIn(_HIDDEN_EVENT_REFUSAL, response.json()["detail"])

    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_nested_groups(self, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort nested groups",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "some_prop",
                                        "value": "some_value",
                                        "type": "person",
                                        "operator": "exact",
                                    },
                                    {
                                        "key": "another_prop",
                                        "type": "person",
                                        # Missing value and operator
                                    },
                                ],
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"],
            "Missing required keys for person filter: value, operator",
        )

    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_is_set_operator(self, patch_capture):
        # Test that is_set operator doesn't require a value
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort is_set",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [{"key": "some_prop", "type": "person", "operator": "is_set"}],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.json()["id"], None)

    @parameterized.expand(
        [
            ("is_date_after", "garbage"),
            ("is_date_before", "garbage"),
            ("is_date_after", "-99999d"),  # Overflow - numbers >= 10,000 are rejected
            ("is_date_before", "10000d"),  # Overflow - exactly 10,000 is rejected
            ("is_date_after", ""),  # Empty string
            ("is_date_before", "9999999999"),  # Very large numeric string causes OverflowError
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_date_operator_invalid_value(self, operator, value, patch_capture):
        # Test that date operators reject invalid date values
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort with invalid date",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "created_at",
                                "type": "person",
                                "operator": operator,
                                "value": value,
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid date value", response.json()["detail"])

    @parameterized.expand(
        [
            ("is_date_after", "-7d"),  # Relative date
            ("is_date_after", "30d"),  # Relative date without minus
            ("is_date_before", "-1w"),  # Relative date weeks
            ("is_date_before", "-1m"),  # Relative date months
            ("is_date_after", "-1y"),  # Relative date years
            ("is_date_after", "-24h"),  # Relative date hours
            ("is_date_after", "9999d"),  # Boundary: 9999 is valid (10000 is rejected)
            ("is_date_after", "2024-01-15"),  # ISO date
            ("is_date_before", "2024-01-15T10:30:00Z"),  # ISO datetime
            ("is_date_after", "2024-01-15T10:30:00+00:00"),  # ISO datetime with timezone
            ("is_date_after", "January 15, 2024"),  # Human readable date
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_date_operator_valid_value(self, operator, value, patch_capture):
        # Test that date operators accept valid date values
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": f"cohort with valid date {operator} {value}",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "created_at",
                                "type": "person",
                                "operator": operator,
                                "value": value,
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.json())
        self.assertNotEqual(response.json()["id"], None)

    @parameterized.expand(
        [
            ("exact", "garbage"),  # Non-date operator accepts any string
            ("icontains", "not-a-date"),  # Non-date operator accepts any string
            ("regex", ".*"),  # Non-date operator accepts any string
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_non_date_operator_accepts_any_value(self, operator, value, patch_capture):
        # Regression test: non-date operators should still accept non-date values
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": f"cohort with {operator} operator",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "some_prop",
                                "type": "person",
                                "operator": operator,
                                "value": value,
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.json())
        self.assertNotEqual(response.json()["id"], None)

    @parameterized.expand(
        [
            ("icontains_single_list", "person", "email", "icontains", ["@example.com"], "@example.com"),
            ("not_icontains_single_list", "person", "email", "not_icontains", ["@example.com"], "@example.com"),
            ("starts_with_single_list", "person", "email", "starts_with", ["admin"], "admin"),
            ("not_starts_with_single_list", "person", "email", "not_starts_with", ["admin"], "admin"),
            ("ends_with_single_list", "person", "email", "ends_with", [".com"], ".com"),
            ("not_ends_with_single_list", "person", "email", "not_ends_with", [".com"], ".com"),
            ("semver_eq_single_list", "person", "app_version", "semver_eq", ["1.2.3"], "1.2.3"),
            ("semver_neq_single_list", "person", "app_version", "semver_neq", ["1.2.3"], "1.2.3"),
            ("semver_gt_single_list", "person", "app_version", "semver_gt", ["1.2.3"], "1.2.3"),
            ("semver_gte_single_list", "person", "app_version", "semver_gte", ["1.2.3"], "1.2.3"),
            ("semver_lt_single_list", "person", "app_version", "semver_lt", ["1.2.3"], "1.2.3"),
            ("semver_lte_single_list", "person", "app_version", "semver_lte", ["1.2.3"], "1.2.3"),
            ("semver_tilde_single_list", "person", "app_version", "semver_tilde", ["1.2.3"], "1.2.3"),
            ("semver_caret_single_list", "person", "app_version", "semver_caret", ["1.2.3"], "1.2.3"),
            ("semver_wildcard_single_list", "person", "app_version", "semver_wildcard", ["1.*"], "1.*"),
            ("unknown_semver_operator_kept", "person", "app_version", "semver_typo", ["1.2.3"], ["1.2.3"]),
            ("is_date_after_single_list", "person", "email", "is_date_after", ["-7d"], "-7d"),
            ("is_date_before_single_list", "person", "email", "is_date_before", ["-7d"], "-7d"),
            (
                "person_metadata_single_list",
                "person_metadata",
                "created_at",
                "is_date_after",
                ["2024-01-01"],
                "2024-01-01",
            ),
            ("icontains_multi_list_kept", "person", "email", "icontains", ["@a.com", "@b.com"], ["@a.com", "@b.com"]),
            ("icontains_plain_string_kept", "person", "email", "icontains", "@example.com", "@example.com"),
            ("icontains_empty_list_kept", "person", "email", "icontains", [], []),
            ("icontains_non_string_element_kept", "person", "email", "icontains", [None], [None]),
            ("exact_single_list_kept", "person", "email", "exact", ["admin"], ["admin"]),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_single_value_operator_unwraps_single_element_list(
        self, _name, filter_type, key, operator, value, expected, patch_capture
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": f"cohort with {operator}",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [{"key": key, "type": filter_type, "operator": operator, "value": value}],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.json())
        cohort = Cohort.objects.get(pk=response.json()["id"])
        assert cohort.filters is not None
        self.assertEqual(cohort.filters["properties"]["values"][0]["value"], expected)

    @patch("posthog.api.cohort.report_user_action")
    def test_cohort_property_validation_cohort_filter(self, patch_capture):
        # First create a cohort to reference
        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "first cohort",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "some_prop",
                                "value": "some_value",
                                "type": "person",
                                "operator": "exact",
                            }
                        ],
                    }
                },
            },
        ).json()

        # Test cohort filter validation
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort with cohort filter",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "id",
                                "type": "cohort",
                                # Missing value (cohort id)
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Missing required keys for cohort filter: value")

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    def test_behavioral_filter_with_operator_and_operator_value(self, patch_capture, patch_on_commit):
        # Valid usage: operator and operator_value present
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "behavioral with operator",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "event_type": "events",
                                "operator": "gte",
                                "operator_value": 5,
                                "time_value": 30,
                                "time_interval": "day",
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        cohort_id = response.json()["id"]
        while response.json()["is_calculating"]:
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}")
        # Should create successfully
        self.assertEqual(response.status_code, 200, response.content)

    @patch("posthog.api.cohort.report_user_action")
    def test_behavioral_filter_missing_operator(self, patch_capture):
        # operator_value present but operator missing
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "behavioral missing operator",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "event_type": "events",
                                "operator_value": 5,
                                "time_value": 30,
                                "time_interval": "day",
                            }
                        ],
                    }
                },
            },
        )
        # Should still succeed, as operator is optional
        self.assertEqual(response.status_code, 201, response.content)

    @patch("posthog.api.cohort.report_user_action")
    def test_behavioral_filter_invalid_operator_value_type(self, patch_capture):
        # operator_value as a list (invalid)
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "behavioral invalid operator_value",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "event_type": "events",
                                "operator": "gte",
                                "operator_value": [5],
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("operator_value", str(response.content))

    @patch("posthog.api.cohort.report_user_action")
    def test_behavioral_filter_extra_field_forbidden(self, patch_capture):
        # Extra field not in model
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "behavioral extra field",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "event_type": "events",
                                "operator": "gte",
                                "operator_value": 5,
                                "not_a_field": 123,
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not_a_field", str(response.content))

    @patch("posthog.api.cohort.report_user_action")
    def test_behavioral_filter_seq_event_types(self, patch_capture):
        # Test with string seq_event
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "behavioral with string seq_event",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "event_type": "events",
                                "seq_event": "reauthentication_completed",
                                "seq_event_type": "events",
                                "time_value": 30,
                                "time_interval": "day",
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        # Test with integer seq_event (action ID)
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "behavioral with integer seq_event",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "event_type": "events",
                                "seq_event": 1,  # action ID
                                "seq_event_type": "actions",
                                "time_value": 30,
                                "time_interval": "day",
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

        # Test with null seq_event
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "behavioral with null seq_event",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": "performed_event",
                                "event_type": "events",
                                "seq_event": None,
                                "seq_event_type": None,
                                "time_value": 30,
                                "time_interval": "day",
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_create_cohort_in_specific_folder(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "Test Cohort in folder",
                "groups": [{"properties": {"prop": "5"}}],
                "_create_in_folder": "Special Folder/Cohorts",
            },
            format="json",
        )
        assert response.status_code == 201, response.json()

        cohort_id = response.json()["id"]
        assert cohort_id is not None

        from posthog.models.file_system.file_system import FileSystem

        fs_entry = FileSystem.objects.filter(team=self.team, ref=str(cohort_id), type="cohort").first()
        assert fs_entry is not None, "A FileSystem entry was not created for this Cohort."
        assert "Special Folder/Cohorts" in fs_entry.path, (
            f"Expected path to include 'Special Folder/Cohorts', got '{fs_entry.path}'."
        )

    def test_cohort_delete_restore_logs_activity(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Activities",
            groups=[{"properties": {"prop": "5"}}],
            created_by=self.user,
        )

        delete_response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            {"deleted": True},
            format="json",
        )
        assert delete_response.status_code == status.HTTP_200_OK

        latest_activity = (
            ActivityLog.objects.filter(scope="Cohort", item_id=str(cohort.pk)).order_by("-created_at").first()
        )
        assert latest_activity is not None
        assert latest_activity.activity == "deleted"

        restore_response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            {"deleted": False},
            format="json",
        )
        assert restore_response.status_code == status.HTTP_200_OK

        restored_activity = (
            ActivityLog.objects.filter(scope="Cohort", item_id=str(cohort.pk)).order_by("-created_at").first()
        )
        assert restored_activity is not None
        assert restored_activity.activity == "restored"

    def test_cohort_restore_can_target_folder(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Foldered",
            groups=[{"properties": {"prop": "5"}}],
            created_by=self.user,
        )

        delete_response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            {"deleted": True},
            format="json",
        )
        assert delete_response.status_code == status.HTTP_200_OK
        assert FileSystem.objects.filter(team=self.team, type="cohort", ref=str(cohort.pk)).count() == 0

        restore_folder = "Restored/Cohorts"
        restore_response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.pk}",
            {"deleted": False, "_create_in_folder": restore_folder},
            format="json",
        )
        assert restore_response.status_code == status.HTTP_200_OK

        fs_entry = FileSystem.objects.get(team=self.team, type="cohort", ref=str(cohort.pk))
        assert fs_entry.path.startswith(f"{restore_folder}/"), fs_entry.path

    @patch("posthog.api.cohort.report_user_action")
    def test_behavioral_filter_with_hogql_event_filter_and_null_value(self, patch_capture):
        payload = {
            "name": "Cohort with HogQL Event Filter and Null Value",
            "filters": {
                "properties": {  # CohortFilters.properties -> Group
                    "type": "OR",
                    "values": [  # Group.values -> list[Union[PropertyFilter, Group]]
                        {
                            "type": "OR",  # Inner Group
                            "values": [
                                {  # PropertyFilter -> BehavioralFilter
                                    "type": "behavioral",
                                    "value": "performed_event",
                                    "negation": False,
                                    "key": "PaymentSuccess",
                                    "event_type": "events",
                                    "event_filters": [  # BehavioralFilter.event_filters
                                        {
                                            "key": "to_date(timestamp) = current_date() - INTERVAL '3 days'",
                                            "type": "hogql",  # HogQLFilter
                                            "value": None,  # Testing this null value
                                        },
                                        {
                                            "key": "planId",
                                            "type": "event",  # EventPropFilter
                                            "value": ["UPSC26STARTERV1"],
                                            "operator": "exact",
                                        },
                                    ],
                                    "explicit_datetime": "-30d",
                                }
                            ],
                        }
                    ],
                }
            },
        }
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data=payload,
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.json())
        cohort_data = response.json()
        self.assertIsNotNone(cohort_data.get("id"))

    def test_remove_person_from_static_cohort(self):
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="Test Static Cohort",
            is_static=True,
        )

        personToRemove = _create_person(
            team_id=self.team.pk,
            distinct_ids=["test-person-to-remove"],
            properties={"email": "test@example.com"},
        )
        personToKeep = _create_person(
            team_id=self.team.pk,
            distinct_ids=["test-person-to-keep"],
            properties={"email": "test@example.com"},
        )
        flush_persons_and_events()
        static_cohort.insert_users_by_list(["test-person-to-remove", "test-person-to-keep"])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/remove_person_from_static_cohort",
            {"person_id": str(personToRemove.uuid)},
            format="json",
        )

        assert response.json() == {"success": True}
        assert response.status_code == 200

        # Verify activity was logged
        activity_response = self._get_cohort_activity(static_cohort.id)
        activity = activity_response["results"]
        assert len(activity) == 1
        activity_entry = activity[0]
        assert activity_entry["activity"] == "person_removed_manually"
        assert activity_entry["scope"] == "Cohort"
        assert activity_entry["item_id"] == str(static_cohort.id)
        assert activity_entry["user"]["email"] == self.user.email

        # Verify only the correct person was removed
        cohort_persons_response = self.client.get(f"/api/cohort/{static_cohort.id}/persons")
        assert cohort_persons_response.status_code == 200
        cohort_persons = cohort_persons_response.json()["results"]
        person_uuids_in_cohort = [p["uuid"] for p in cohort_persons]
        assert str(personToRemove.uuid) not in person_uuids_in_cohort
        assert str(personToKeep.uuid) in person_uuids_in_cohort

    def test_remove_person_from_static_cohort_validation_errors(self):
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="Test Static Cohort",
            is_static=True,
        )

        dynamic_cohort = Cohort.objects.create(
            team=self.team,
            name="Test Dynamic Cohort",
            is_static=False,
        )

        # Test missing person_id
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/remove_person_from_static_cohort",
            {},
            format="json",
        )
        assert response.status_code == 400
        assert "person_id is required" in response.json()["detail"]

        # Test non-string person_id
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/remove_person_from_static_cohort",
            {"person_id": 123},
            format="json",
        )
        assert response.status_code == 400
        assert "person_id must be a string" in response.json()["detail"]

        # Test person_id that is not a valid UUID
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/remove_person_from_static_cohort",
            {"person_id": "a"},
            format="json",
        )
        assert response.status_code == 400
        assert "person_id must be a valid UUID" in response.json()["detail"]

        # Test non-static cohort
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{dynamic_cohort.id}/remove_person_from_static_cohort",
            {"person_id": "some-uuid"},
            format="json",
        )
        assert response.status_code == 400
        assert "Can only remove users from static cohorts" in response.json()["detail"]

    def test_add_persons_to_static_cohort(self):
        static_cohort = Cohort.objects.create(team=self.team, name="Test Static Cohort", is_static=True)
        person = _create_person(team_id=self.team.pk, distinct_ids=["test-person-to-add"])
        flush_persons_and_events()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/add_persons_to_static_cohort",
            {"person_ids": [str(person.uuid)]},
            format="json",
        )

        assert response.status_code == 200, response.json()
        assert _cohort_member_uuids(self.team.pk, static_cohort) == {str(person.uuid)}

    def test_add_persons_to_static_cohort_updates_count_and_logs_activity(self):
        static_cohort = Cohort.objects.create(team=self.team, name="Test Static Cohort", is_static=True)
        p1 = _create_person(team_id=self.team.pk, distinct_ids=["p1"])
        p2 = _create_person(team_id=self.team.pk, distinct_ids=["p2"])
        flush_persons_and_events()

        with patch("posthog.tasks.calculate_cohort.schedule_static_cohort_count_refresh") as mock_schedule:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/add_persons_to_static_cohort",
                {"person_ids": [str(p1.uuid), str(p2.uuid)]},
                format="json",
            )

        assert response.status_code == 200, response.json()
        mock_schedule.assert_not_called()
        static_cohort.refresh_from_db()
        assert static_cohort.count == 2
        assert ActivityLog.objects.filter(
            team_id=self.team.pk,
            scope="Cohort",
            item_id=str(static_cohort.id),
            activity="persons_added_manually",
        ).exists()

    def test_add_persons_count_refresh_failure_does_not_mask_insert_error(self):
        static_cohort = Cohort.objects.create(team=self.team, name="Test Static Cohort", is_static=True)
        p1 = _create_person(team_id=self.team.pk, distinct_ids=["p1"])
        flush_persons_and_events()

        with (
            patch(
                "products.cohorts.backend.models.cohort.Cohort.insert_users_list_by_uuid",
                side_effect=RuntimeError("insert boom"),
            ),
            patch(
                "posthog.tasks.calculate_cohort._recount_static_cohort",
                side_effect=RuntimeError("recount boom"),
            ),
            patch("posthog.api.cohort.capture_exception") as mock_capture,
            patch("posthog.exceptions.capture_exception", return_value=None) as mock_request_capture,
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/add_persons_to_static_cohort",
                {"person_ids": [str(p1.uuid)]},
                format="json",
            )

        assert response.status_code == 500
        mock_request_capture.assert_called_once()
        assert str(mock_request_capture.call_args.args[0]) == "insert boom"
        mock_capture.assert_called_once()
        assert str(mock_capture.call_args.args[0]) == "recount boom"
        assert not ActivityLog.objects.filter(
            team_id=self.team.pk,
            scope="Cohort",
            item_id=str(static_cohort.id),
            activity="persons_added_manually",
        ).exists()

    def test_add_persons_to_static_cohort_fails_when_personhog_insert_raises(self):
        static_cohort = Cohort.objects.create(team=self.team, name="Test Static Cohort", is_static=True)
        p1 = _create_person(team_id=self.team.pk, distinct_ids=["p1"])
        flush_persons_and_events()

        with (
            patch(
                "products.cohorts.backend.models.util.insert_cohort_members",
                side_effect=RuntimeError("personhog down"),
            ),
            patch("posthog.exceptions.capture_exception", return_value=None) as mock_request_capture,
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/add_persons_to_static_cohort",
                {"person_ids": [str(p1.uuid)]},
                format="json",
            )

        assert response.status_code == 500
        mock_request_capture.assert_called_once()
        assert str(mock_request_capture.call_args.args[0]) == "personhog down"

        static_cohort.refresh_from_db()
        assert static_cohort.last_calculation is None
        assert not static_cohort.is_calculating
        assert not ActivityLog.objects.filter(
            team_id=self.team.pk,
            scope="Cohort",
            item_id=str(static_cohort.id),
            activity="persons_added_manually",
        ).exists()

    @parameterized.expand(
        [
            ("idle_clears_errors", False, None, 0),
            ("calculating_keeps_errors", True, None, 2),
            ("insert_error_keeps_errors", False, RuntimeError("insert boom"), 2),
        ]
    )
    def test_add_persons_resets_errors_calculating_only_on_idle_success(
        self, _name: str, is_calculating: bool, insert_error: Exception | None, expected_errors: int
    ) -> None:
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="Failed Static Cohort",
            is_static=True,
            is_calculating=is_calculating,
            errors_calculating=2,
        )
        person = create_person(team=self.team, distinct_ids=["clear-error-person"])
        flush_persons_and_events()

        if insert_error is not None:
            with (
                patch(
                    "products.cohorts.backend.models.cohort.Cohort.insert_users_list_by_uuid",
                    side_effect=insert_error,
                ),
                patch("posthog.exceptions.capture_exception", return_value=None),
            ):
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/add_persons_to_static_cohort",
                    {"person_ids": [str(person.uuid)]},
                    format="json",
                )
            self.assertEqual(response.status_code, 500)
        else:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/add_persons_to_static_cohort",
                {"person_ids": [str(person.uuid)]},
                format="json",
            )
            self.assertEqual(response.status_code, 200)

        static_cohort.refresh_from_db()
        self.assertEqual(static_cohort.errors_calculating, expected_errors)

    @parameterized.expand([(CLICKHOUSE_QUORUM_LOCKED_CODE,), (CLICKHOUSE_UNKNOWN_STATUS_OF_INSERT_CODE,)])
    def test_add_persons_returns_503_with_retry_after_when_replace_holds_quorum_lock(self, ch_error_code: int) -> None:
        from posthog.errors import InternalCHQueryError

        static_cohort = Cohort.objects.create(
            team=self.team,
            name="Replacing Cohort",
            is_static=True,
            is_calculating=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
        )
        person = create_person(team=self.team, distinct_ids=["locked-add"])
        flush_persons_and_events()
        locked = InternalCHQueryError("quorum failure", code=ch_error_code)

        with (
            patch("products.cohorts.backend.models.util.sync_execute", side_effect=locked),
            patch("products.cohorts.backend.models.util.time.sleep"),
            patch("posthog.tasks.calculate_cohort.schedule_static_cohort_count_refresh"),
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/add_persons_to_static_cohort",
                {"person_ids": [str(person.uuid)]},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE, response.json())
        self.assertEqual(response["Retry-After"], "7")
        self.assertIn("This cohort is being replaced. Try again shortly.", response.json()["detail"])
        self.assertEqual(count_cohort_members(self.team.pk, static_cohort.pk, consistency="strong"), 0)

    @patch("posthog.tasks.calculate_cohort.schedule_static_cohort_count_refresh")
    def test_add_persons_during_a_replace_keeps_the_replace_running(self, mock_schedule_refresh: MagicMock) -> None:
        # An add during a replace writes a fresh ClickHouse row so the prune keeps the person. If one add-persons call
        # released is_calculating, a later call that re-adds an existing member would write no fresh row, and the
        # replace would prune that member.
        from posthog.models.person.sql import PERSON_STATIC_COHORT_TABLE

        static_cohort = Cohort.objects.create(team=self.team, name="Replacing", is_static=True)
        existing = _create_person(team_id=self.team.pk, distinct_ids=["existing-member"])
        added = _create_person(team_id=self.team.pk, distinct_ids=["added-member"])
        flush_persons_and_events()
        static_cohort.insert_users_list_by_uuid([str(existing.uuid)], team_id=self.team.pk)
        Cohort.objects.filter(pk=static_cohort.pk).update(
            is_calculating=True,
            pending_population_mode=CohortPopulationMode.REPLACE,
            population_marker=timezone.now().replace(microsecond=0),
        )

        for person in (added, existing):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/add_persons_to_static_cohort",
                {"person_ids": [str(person.uuid)]},
                format="json",
            )
            assert response.status_code == 200, response.json()

        static_cohort.refresh_from_db()
        assert (static_cohort.is_calculating, static_cohort.pending_population_mode) == (
            True,
            CohortPopulationMode.REPLACE,
        )
        existing_rows = sync_execute(
            f"SELECT count() FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s AND person_id = %(person_id)s",
            {"team_id": self.team.pk, "cohort_id": static_cohort.pk, "person_id": str(existing.uuid)},
        )[0][0]
        assert existing_rows == 2
        assert mock_schedule_refresh.call_count == 2

    @parameterized.expand(
        [
            (
                "dynamic_cohort",
                False,
                {"person_ids": ["12345678-1234-1234-1234-123456789abc"]},
                "cohort_not_static",
                None,
            ),
            (
                "unknown_uuid",
                True,
                {"person_ids": ["12345678-1234-1234-1234-123456789abc"]},
                "no_matching_persons",
                None,
            ),
            ("distinct_id", True, {"person_ids": ["user@example.com"]}, "invalid_input", "person_ids__0"),
            ("missing_person_ids", True, {}, "required", "person_ids"),
        ]
    )
    def test_add_persons_to_static_cohort_validation_errors(
        self, _name: str, is_static: bool, payload: dict, expected_code: str, expected_attr: str | None
    ):
        cohort = Cohort.objects.create(team=self.team, name="Test Cohort", is_static=is_static)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/add_persons_to_static_cohort",
            payload,
            format="json",
        )

        assert response.status_code == 400
        assert response.json()["code"] == expected_code
        assert response.json()["attr"] == expected_attr

    def test_remove_person_from_static_cohort_person_does_not_exist(self):
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="Test Static Cohort",
            is_static=True,
        )
        # Person does not exist at all
        not_existant_person_UUID = "12345678-1234-1234-1234-123456789abc"
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/remove_person_from_static_cohort",
            {"person_id": not_existant_person_UUID},
            format="json",
        )
        assert response.status_code == 404
        assert "Person with this UUID does not exist" in response.json()["detail"]

    def test_remove_person_from_static_cohort_person_in_ch_but_not_pg(self):
        """
        Test that removal succeeds when person exists in ClickHouse but not PostgreSQL.
        This simulates the CH/PG sync issue where data exists in CH but not PG.
        """
        from posthog.models.person.sql import PERSON_STATIC_COHORT_TABLE

        from products.cohorts.backend.models.util import insert_static_cohort

        static_cohort = Cohort.objects.create(
            team=self.team,
            name="Test Static Cohort",
            is_static=True,
        )
        person = _create_person(
            team_id=self.team.pk,
            distinct_ids=["test-person-ch-only"],
            properties={"email": "chonly@example.com"},
        )
        flush_persons_and_events()

        # Insert directly into ClickHouse WITHOUT inserting into PostgreSQL CohortPeople
        # This simulates the sync issue where CH has data but PG doesn't
        insert_static_cohort([person.uuid], static_cohort.id, team_id=self.team.pk)

        # Verify person is in CH
        ch_count_before = sync_execute(
            f"SELECT count() FROM {PERSON_STATIC_COHORT_TABLE} WHERE person_id = %(person_id)s AND cohort_id = %(cohort_id)s AND team_id = %(team_id)s",
            {"person_id": str(person.uuid), "cohort_id": static_cohort.id, "team_id": self.team.pk},
        )[0][0]
        assert ch_count_before >= 1, "Person should be in ClickHouse before removal"

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/remove_person_from_static_cohort",
            {"person_id": str(person.uuid)},
            format="json",
        )

        # Removal succeeds even though person wasn't in PG
        assert response.status_code == 200
        assert response.json()["success"] is True

        # Verify person was actually removed from ClickHouse
        # Note: CH DELETE is async (mutations_sync=0), so we may need to wait or use FINAL
        ch_count_after = sync_execute(
            f"SELECT count() FROM {PERSON_STATIC_COHORT_TABLE} FINAL WHERE person_id = %(person_id)s AND cohort_id = %(cohort_id)s AND team_id = %(team_id)s",
            {"person_id": str(person.uuid), "cohort_id": static_cohort.id, "team_id": self.team.pk},
        )[0][0]
        assert ch_count_after == 0, "Person should be removed from ClickHouse after removal"

    def test_remove_person_from_static_cohort_person_not_in_either(self):
        """
        Test that removal succeeds when person exists but is not in either CH or PG.
        This tests the idempotent behavior - removal is a no-op but still succeeds.
        """
        static_cohort = Cohort.objects.create(
            team=self.team,
            name="Test Static Cohort",
            is_static=True,
        )
        # Person exists but is not in the cohort (not in PG CohortPeople, and not in CH either)
        person = _create_person(
            team_id=self.team.pk,
            distinct_ids=["test-person-not-in-cohort"],
            properties={"email": "notincohort@example.com"},
        )
        flush_persons_and_events()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{static_cohort.id}/remove_person_from_static_cohort",
            {"person_id": str(person.uuid)},
            format="json",
        )

        # Removal succeeds - idempotent operation
        assert response.status_code == 200
        assert response.json()["success"] is True

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("products.cohorts.backend.models.dependencies._on_cohort_changed")
    @patch("posthog.tasks.calculate_cohort.increment_version_and_enqueue_calculate_cohort")
    def test_cohort_update_recalculated_after_caching(
        self,
        patch_calculate: MagicMock,
        patch_cohort_changed: MagicMock,
        patch_on_commit: MagicMock,
    ) -> None:
        calls = []
        patch_calculate.side_effect = lambda *a, **kw: calls.append(patch_calculate)
        patch_cohort_changed.side_effect = lambda *a, **kw: calls.append(patch_cohort_changed)

        response_a = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "cohort A", "groups": [{"properties": {"team_id": 5}}]},
        )

        response_b = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{response_a.json()['id']}",
            data={
                "name": "cohort A",
                "groups": [{"properties": [{"key": "email", "value": "email@example.org"}]}],
            },
        )

        self.assertEqual(response_b.status_code, 200, response_a.json())
        self.assertEqual(patch_cohort_changed.call_count, 2)
        self.assertEqual(patch_calculate.call_count, 2)
        self.assertEqual(
            calls,
            [
                patch_cohort_changed,
                patch_calculate,
                patch_cohort_changed,
                patch_calculate,
            ],
        )

    @patch("django.db.transaction.on_commit", side_effect=lambda func: func())
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.chain")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.si")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cohort_dependencies_calculated(
        self,
        patch_calculate_cohort_delay,
        patch_calculate_cohort_si,
        patch_chain,
        patch_capture,
        patch_on_commit,
    ) -> None:
        mock_chain_instance = MagicMock()
        patch_chain.return_value = mock_chain_instance

        # Count total calculation calls (both delay and chain)
        def get_total_calculation_calls():
            return patch_calculate_cohort_delay.call_count + patch_chain.call_count

        # Cohort A
        response_a = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "cohort A", "groups": [{"properties": {"team_id": 5}}]},
        )
        self.assertEqual(get_total_calculation_calls(), 1)

        # Cohort B that depends on Cohort A
        response_b = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort B",
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "cohort",
                                "value": response_a.json()["id"],
                                "key": "id",
                            }
                        ]
                    }
                ],
            },
        )

        self.assertEqual(get_total_calculation_calls(), 2)

        # Cohort C that depends on Cohort B
        response_c = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "cohort C",
                "groups": [
                    {
                        "properties": [
                            {
                                "type": "cohort",
                                "value": response_b.json()["id"],
                                "key": "id",
                            }
                        ]
                    }
                ],
            },
        )
        self.assertEqual(get_total_calculation_calls(), 3)

        # Update Cohort A, should trigger dependency recalculation of B, then C
        self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{response_a.json()['id']}",
            data={
                "name": "Cohort A, reloaded",
                "groups": [
                    {
                        "properties": [
                            {
                                "key": "$some_prop",
                                "type": "person",
                                "operator": "is_set",
                            }
                        ]
                    }
                ],
            },
        )

        self.assertEqual(get_total_calculation_calls(), 4)

        # Verify that all 3 cohorts (A, B, C) were included in the dependency chain to be recalculated
        si_calls = patch_calculate_cohort_si.call_args_list
        chain_cohort_ids = [call[0][0] for call in si_calls[-3:]]  # Last 3 si() calls for the chain
        expected_cohort_ids = {
            response_a.json()["id"],
            response_b.json()["id"],
            response_c.json()["id"],
        }
        self.assertEqual(set(chain_cohort_ids), expected_cohort_ids)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_config_version_2_flags_use_the_cohorts_their_rules_target(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]
        cohort_property = {"key": "id", "value": cohort_id, "type": "cohort"}
        # Written past the validator, which does not admit cohort targeting yet.
        FeatureFlag.objects.create(
            team=self.team,
            filters={
                "version": 2,
                "return_type": "boolean",
                "default_value": False,
                "rules": [
                    {
                        "id": "11111111-1111-4111-8111-111111111111",
                        "rule_type": "targeted_release",
                        "targeting": {"properties": [cohort_property]},
                        "value": True,
                    }
                ],
            },
            name="Rules flag using cohort",
            key="rules-flag",
            created_by=self.user,
            active=True,
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters={"version": 3, "groups": [{"properties": [cohort_property]}]},
            name="Unreadable flag",
            key="unreadable-flag",
            created_by=self.user,
            active=True,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([flag["key"] for flag in response.json()["feature_flags"]["results"]], ["rules-flag"])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": "$pageview",
                                "event_type": "events",
                                "time_value": 1,
                                "time_interval": "day",
                                "value": "performed_event",
                                "type": "behavioral",
                            }
                        ],
                    }
                }
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "behavioral_cohort_found")

        response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort_id}", data={"deleted": True})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Rules flag using cohort", response.json()["detail"])
        self.assertNotIn("Unreadable flag", response.json()["detail"])

    @parameterized.expand(
        [
            ("active", {"active": True}, False, False, True),
            ("disabled", {"active": False}, False, False, True),
            ("disabled_with_non_numeric_cohort_id", {"active": False}, False, True, True),
            ("stopped_survey_targeting", {"active": False}, True, False, True),
            ("archived", {"active": False, "archived": True}, False, False, False),
            ("soft_deleted", {"active": True, "deleted": True}, False, False, False),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_deleting_cohort_used_in_feature_flag(
        self,
        _name: str,
        flag_state: dict[str, bool],
        survey_targeting: bool,
        non_numeric_cohort_id: bool,
        blocks: bool,
        patch_calculate_cohort: MagicMock,
        patch_capture: MagicMock,
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        groups = [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]
        if non_numeric_cohort_id:
            groups.insert(0, {"properties": [{"key": "id", "value": "not-an-id", "type": "cohort"}]})
        flag = FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": groups},
            name="Flag using cohort",
            key="cohort-flag",
            created_by=self.user,
            **flag_state,
        )
        if survey_targeting:
            Survey.objects.create(
                team=self.team,
                name="Stopped survey",
                type=Survey.SurveyType.POPOVER,
                questions=[{"id": "q1", "type": "open", "question": "Hi"}],
                targeting_flag=flag,
            )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        if blocks:
            expected_detail = (
                "This cohort is used in 1 feature flag(s): Flag using cohort. "
                "Remove the cohort from these flags, or archive the flags, before deleting it."
            )
            if survey_targeting:
                expected_detail += (
                    " For a survey's targeting flag, change the survey's targeting or delete the survey instead."
                )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
            self.assertEqual(response.json()["detail"], expected_detail)
        else:
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(Cohort.objects.get(id=cohort_id).deleted, not blocks)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_blocked_delete_hides_names_of_flags_the_member_cannot_view(
        self, patch_calculate_cohort: MagicMock, patch_capture: MagicMock
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]
        filters = {"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]}
        # A flag's creator keeps access, so another member creates the hidden flag.
        hidden_flag = FeatureFlag.objects.create(
            team=self.team,
            filters=filters,
            name="Hidden flag",
            key="hidden-flag",
            active=False,
            created_by=self._create_user("flag-owner@example.com"),
        )
        FeatureFlag.objects.create(
            team=self.team, filters=filters, name="Visible flag", key="visible-flag", created_by=self.user
        )
        AccessControl.objects.create(
            team=self.team,
            resource="feature_flag",
            resource_id=str(hidden_flag.id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort_id}", data={"deleted": True})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(
            response.json()["detail"],
            "This cohort is used in 2 feature flag(s): Visible flag and 1 more. "
            "Remove the cohort from these flags, or archive the flags, before deleting it.",
        )

    def _create_experiment_on_cohort(
        self, cohort_value: int | str, place: str, name: str, team_id: int | None = None, **state: Any
    ) -> int:
        cohort_filter = {"key": "id", "type": "cohort", "value": cohort_value, "operator": "in"}
        metric = {
            "kind": "ExperimentMetric",
            "metric_type": "mean",
            "source": {"kind": "EventsNode", "event": "purchase", "properties": [cohort_filter]},
        }
        flag = FeatureFlag.objects.create(team=self.team, key=f"flag-{name.lower().replace(' ', '-')}")
        experiment_id = create_experiment(
            team_id=team_id or self.team.id,
            feature_flag_id=flag.id,
            name=name,
            exposure_criteria=(
                {
                    "exposure_config": {
                        "kind": "ExperimentEventExposureConfig",
                        "event": "$pageview",
                        "properties": [cohort_filter],
                    }
                }
                if place == "exposure_criteria"
                else None
            ),
            metrics=[metric] if place == "metric" else None,
            metrics_secondary=[metric] if place == "secondary_metric" else None,
            **state,
        )
        if place == "shared_metric":
            saved_metric_id = create_saved_metric(team_id=self.team.id, name="Shared metric", query=metric)
            link_saved_metric(experiment_id=experiment_id, saved_metric_id=saved_metric_id)
        return experiment_id

    @parameterized.expand(
        [
            (
                "running_exposure_criteria",
                "exposure_criteria",
                {"start_date": datetime(2026, 1, 1, tzinfo=UTC)},
                False,
                True,
            ),
            ("draft_metric", "metric", {}, False, True),
            ("id_stored_as_text", "secondary_metric", {}, True, True),
            (
                "ended_shared_metric",
                "shared_metric",
                {"start_date": datetime(2026, 1, 1, tzinfo=UTC), "end_date": datetime(2026, 2, 1, tzinfo=UTC)},
                False,
                True,
            ),
            (
                "archived",
                "exposure_criteria",
                {
                    "start_date": datetime(2026, 1, 1, tzinfo=UTC),
                    "end_date": datetime(2026, 2, 1, tzinfo=UTC),
                    "archived": True,
                },
                False,
                False,
            ),
            ("soft_deleted", "metric", {"deleted": True}, False, False),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_deleting_cohort_used_in_experiment(
        self,
        _name: str,
        place: str,
        state: dict[str, Any],
        id_as_text: bool,
        blocks: bool,
        patch_calculate_cohort: MagicMock,
        patch_capture: MagicMock,
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]
        self._create_experiment_on_cohort(str(cohort_id) if id_as_text else cohort_id, place, "Checkout test", **state)

        response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort_id}", data={"deleted": True})

        if blocks:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
            self.assertEqual(
                response.json()["detail"],
                "This cohort is used in 1 experiment(s): Checkout test. Remove the cohort from their exposure "
                "criteria and metrics, or archive the experiments that have ended, before deleting it.",
            )
        else:
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(Cohort.objects.get(id=cohort_id).deleted, not blocks)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_hides_names_of_experiments_the_member_cannot_view(
        self, patch_calculate_cohort: MagicMock, patch_capture: MagicMock
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]
        # An experiment's creator keeps access, so another member creates the hidden experiment.
        hidden_id = self._create_experiment_on_cohort(
            cohort_id,
            "exposure_criteria",
            "Hidden experiment",
            created_by_id=self._create_user("experiment-owner@example.com").id,
        )
        visible_id = self._create_experiment_on_cohort(
            cohort_id, "metric", "Visible experiment", created_by_id=self.user.id
        )
        AccessControl.objects.create(
            team=self.team,
            resource="experiment",
            resource_id=str(hidden_id),
            access_level="none",
            organization_member=self.organization_membership,
        )

        response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort_id}", data={"deleted": True})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(
            response.json()["detail"],
            "This cohort is used in 2 experiment(s): Visible experiment and 1 more. Remove the cohort from their "
            "exposure criteria and metrics, or archive the experiments that have ended, before deleting it.",
        )
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(
            response.json()["experiments"],
            {"results": [{"id": visible_id, "name": "Visible experiment"}], "total": 1, "hidden": 1, "has_more": False},
        )

    @parameterized.expand(
        [
            ("without_experiment_read", ["cohort:write"], False, False),
            ("with_experiment_read", ["cohort:write", "experiment:read"], False, True),
            ("experiment_in_another_environment", ["cohort:write", "experiment:read"], True, False),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_blocked_delete_names_experiments_only_for_experiment_readers(
        self,
        _name: str,
        scopes: list[str],
        in_sibling_environment: bool,
        names_shown: bool,
        patch_calculate_cohort: MagicMock,
        patch_capture: MagicMock,
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]
        sibling = Team.objects.create(organization=self.organization, project=self.team.project, name="Staging")
        self._create_experiment_on_cohort(
            cohort_id,
            "metric",
            "Checkout test",
            team_id=sibling.id if in_sibling_environment else None,
            created_by_id=self.user.id,
        )
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("used in 1 experiment(s)", response.json()["detail"])
        self.assertEqual("Checkout test" in response.json()["detail"], names_shown)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_multiple_active_feature_flags(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]},
            name="First Flag",
            key="first-flag",
            created_by=self.user,
            active=True,
        )

        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]},
            name="Second Flag",
            key="second-flag",
            created_by=self.user,
            active=True,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        detail = response.json()["detail"]
        self.assertIn("First Flag", detail)
        self.assertIn("Second Flag", detail)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_can_delete_cohort_not_used_in_feature_flags(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        cohort = Cohort.objects.get(id=cohort_id)
        self.assertTrue(cohort.deleted)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_test_account_filters(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Add cohort to test_account_filters
        self.team.test_account_filters = [{"key": "id", "value": cohort_id, "type": "cohort"}]
        self.team.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This cohort is used in 'Filter out internal and test users' for 1 environment(s):",
            response.json()["detail"],
        )
        self.assertIn(f"{self.team.name} (environment {self.team.id})", response.json()["detail"])
        self.assertIn(
            "cohort deletion blocked",
            [call.args[1] for call in patch_capture.call_args_list],
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_multiple_teams_test_account_filters(
        self, patch_calculate_cohort, patch_capture
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Add cohort to test_account_filters for multiple teams
        self.team.test_account_filters = [{"key": "id", "value": cohort_id, "type": "cohort"}]
        self.team.save()

        team2 = Team.objects.create(organization=self.organization, project=self.team.project, name="Team 2")
        team2.test_account_filters = [{"key": "id", "value": cohort_id, "type": "cohort"}]
        team2.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        detail = response.json()["detail"]
        self.assertIn(
            "This cohort is used in 'Filter out internal and test users' for 2 environment(s):",
            detail,
        )
        self.assertIn(self.team.name, detail)
        self.assertIn(team2.name, detail)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_can_delete_cohort_not_used_in_test_account_filters(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Add a different cohort to test_account_filters
        other_cohort = Cohort.objects.create(
            team=self.team, name="Other Cohort", groups=[{"properties": {"team_id": 6}}]
        )
        self.team.test_account_filters = [{"key": "id", "value": other_cohort.id, "type": "cohort"}]
        self.team.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        cohort = Cohort.objects.get(id=cohort_id)
        self.assertTrue(cohort.deleted)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_insight(self, patch_calculate_cohort, patch_capture):
        from products.product_analytics.backend.facade.models import Insight

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Create an insight that uses the cohort
        Insight.objects.create(
            team=self.team,
            name="Test Insight",
            query={"properties": [{"type": "cohort", "value": cohort_id}]},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This cohort is used in 1 insight(s): Test Insight",
            response.json()["detail"],
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_multiple_insights(self, patch_calculate_cohort, patch_capture):
        from products.product_analytics.backend.facade.models import Insight

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Create multiple insights that use the cohort
        Insight.objects.create(
            team=self.team,
            name="First Insight",
            query={"properties": [{"type": "cohort", "value": cohort_id}]},
        )
        Insight.objects.create(
            team=self.team,
            name="Second Insight",
            query={"properties": [{"type": "cohort", "value": cohort_id}]},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        detail = response.json()["detail"]
        self.assertIn("This cohort is used in 2 insight(s):", detail)
        self.assertIn("First Insight", detail)
        self.assertIn("Second Insight", detail)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_more_than_five_insights(self, patch_calculate_cohort, patch_capture):
        from products.product_analytics.backend.facade.models import Insight

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Create 7 insights that use the cohort in breakdown filter
        for i in range(7):
            Insight.objects.create(
                team=self.team,
                name=f"Insight {i + 1}",
                query={
                    "source": {
                        "breakdownFilter": {
                            "breakdown_type": "cohort",
                            "breakdown": [cohort_id],
                        }
                    }
                },
            )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        detail = response.json()["detail"]
        self.assertIn("This cohort is used in 7 insight(s):", detail)
        # Should list first 5 insights
        self.assertIn("Insight 1", detail)
        self.assertIn("Insight 2", detail)
        self.assertIn("Insight 3", detail)
        self.assertIn("Insight 4", detail)
        self.assertIn("Insight 5", detail)
        # Should cap at 5 and mention the remaining
        self.assertIn("and 2 more", detail)
        # Should NOT list insights 6 and 7 individually
        self.assertNotIn("Insight 6", detail)
        self.assertNotIn("Insight 7", detail)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_can_delete_cohort_not_used_in_insights(self, patch_calculate_cohort, patch_capture):
        from products.product_analytics.backend.facade.models import Insight

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Create an insight that uses a different cohort
        other_cohort = Cohort.objects.create(
            team=self.team, name="Other Cohort", groups=[{"properties": {"team_id": 6}}]
        )
        Insight.objects.create(
            team=self.team,
            name="Test Insight",
            query={"properties": [{"type": "cohort", "value": other_cohort.id}]},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        cohort = Cohort.objects.get(id=cohort_id)
        self.assertTrue(cohort.deleted)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_breakdown_filter(self, patch_calculate_cohort, patch_capture):
        from products.product_analytics.backend.facade.models import Insight

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Create an insight that uses the cohort in breakdown filter
        Insight.objects.create(
            team=self.team,
            name="Breakdown Insight",
            query={
                "source": {
                    "breakdownFilter": {
                        "breakdown_type": "cohort",
                        "breakdown": [cohort_id],
                    }
                }
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This cohort is used in 1 insight(s): Breakdown Insight",
            response.json()["detail"],
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_deeply_nested_properties(self, patch_calculate_cohort, patch_capture):
        from products.product_analytics.backend.facade.models import Insight

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Test Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # Create an insight with cohort deeply nested in series properties
        Insight.objects.create(
            team=self.team,
            name="Nested Properties Insight",
            query={
                "source": {
                    "series": [
                        {
                            "kind": "EventsNode",
                            "event": "$pageview",
                            "properties": [{"type": "cohort", "value": cohort_id}],
                        }
                    ]
                }
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This cohort is used in 1 insight(s): Nested Properties Insight",
            response.json()["detail"],
        )

    @parameterized.expand(
        [
            ("filters", "filters", int, status.HTTP_400_BAD_REQUEST),
            ("legacy_groups", "groups", int, status.HTTP_400_BAD_REQUEST),
            ("legacy_groups_with_string_id", "groups", str, status.HTTP_400_BAD_REQUEST),
            ("legacy_groups_beside_filters", "groups_beside_filters", int, status.HTTP_200_OK),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_another_cohort(
        self, _name: str, field: str, id_type: type, expected_status: int, patch_calculate_cohort, patch_capture
    ) -> None:
        # Create base cohort
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Base Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        base_cohort_id = response.json()["id"]

        reference = {"type": "cohort", "key": "id", "value": id_type(base_cohort_id)}
        email_filter = {"type": "person", "key": "email", "operator": "icontains", "value": "@example.com"}
        criteria_by_field: dict[str, dict[str, Any]] = {
            "filters": {"filters": {"properties": {"type": "AND", "values": [reference]}}},
            "groups": {"groups": [{"properties": [reference]}]},
            # Cohort.properties ignores groups when filters is set.
            "groups_beside_filters": {
                "filters": {"properties": {"type": "AND", "values": [email_filter]}},
                "groups": [{"properties": [reference]}],
            },
        }
        dependent_response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts", data={"name": "Dependent Cohort", **criteria_by_field[field]}
        )
        self.assertEqual(dependent_response.status_code, status.HTTP_201_CREATED)

        # Try to delete the base cohort
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{base_cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_400_BAD_REQUEST:
            self.assertIn(
                "This cohort is used as criteria in 1 other cohort(s): Dependent Cohort",
                response.json()["detail"],
            )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_multiple_cohorts(self, patch_calculate_cohort, patch_capture):
        # Create base cohort
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Base Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        base_cohort_id = response.json()["id"]

        # Create multiple dependent cohorts
        for i in range(3):
            dependent_response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts",
                data={
                    "name": f"Dependent Cohort {i + 1}",
                    "filters": {
                        "properties": {
                            "type": "AND",
                            "values": [{"type": "cohort", "key": "id", "value": base_cohort_id}],
                        }
                    },
                },
            )
            self.assertEqual(dependent_response.status_code, status.HTTP_201_CREATED)

        # Try to delete the base cohort
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{base_cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This cohort is used as criteria in 3 other cohort(s):",
            response.json()["detail"],
        )
        self.assertIn("Dependent Cohort", response.json()["detail"])

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_cannot_delete_cohort_used_in_nested_cohort_filters(self, patch_calculate_cohort, patch_capture):
        # Create base cohort
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Base Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        base_cohort_id = response.json()["id"]

        # Create dependent cohort with nested AND/OR structure
        dependent_response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "Complex Dependent Cohort",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "type": "cohort",
                                        "key": "id",
                                        "value": base_cohort_id,
                                    },
                                    {
                                        "type": "person",
                                        "key": "email",
                                        "operator": "icontains",
                                        "value": "@posthog.com",
                                    },
                                ],
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(dependent_response.status_code, status.HTTP_201_CREATED)

        # Try to delete the base cohort
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{base_cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This cohort is used as criteria in 1 other cohort(s): Complex Dependent Cohort",
            response.json()["detail"],
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_can_delete_cohort_not_used_in_other_cohorts(self, patch_calculate_cohort, patch_capture):
        # Create two independent cohorts
        response1 = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Cohort 1", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort1_id = response1.json()["id"]

        self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Cohort 2", "groups": [{"properties": {"team_id": 6}}]},
        )

        # Delete cohort 1 should succeed since cohort 2 doesn't reference it
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort1_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        cohort = Cohort.objects.get(id=cohort1_id)
        self.assertTrue(cohort.deleted)

    def test_cohort_last_error_message_from_calculation_history(self):
        """Test that API returns friendly error message from failed calculation"""
        from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
        from products.cohorts.backend.models.util import CohortErrorCode

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            errors_calculating=1,
        )

        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now(),
            finished_at=timezone.now(),
            error="ClickHouse query timeout after 1200 seconds",
            error_code=CohortErrorCode.TIMEOUT,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(response.json()["last_error_message"])
        self.assertIn("taking too long", response.json()["last_error_message"].lower())

    @parameterized.expand(
        [
            ("dynamic", False, True),
            ("static", True, False),
        ]
    )
    def test_cohort_last_error_message_promises_a_retry_only_when_one_will_run(
        self, _name: str, is_static: bool, promises_retry: bool
    ):
        from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
        from products.cohorts.backend.models.util import CohortErrorCode

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            is_static=is_static,
            errors_calculating=1,
        )

        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now(),
            finished_at=timezone.now(),
            error="The system was busy when this cohort was scheduled to calculate.",
            error_code=CohortErrorCode.CAPACITY,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        message = response.json()["last_error_message"].lower()
        self.assertIn("system was busy", message)
        # The periodic queue excludes static cohorts and the stuck sweeper only matches one still
        # calculating, so a static cohort must not be told to wait for a retry that never comes.
        self.assertEqual("automatically retry" in message, promises_retry)

    def test_cohort_last_error_message_in_list_view(self):
        """Test that list view includes last_error_message via annotation"""
        from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
        from products.cohorts.backend.models.util import CohortErrorCode

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            errors_calculating=1,
        )

        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now(),
            finished_at=timezone.now(),
            error="Memory limit exceeded",
            error_code=CohortErrorCode.MEMORY_LIMIT,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        cohort_data = next(c for c in response.json()["results"] if c["id"] == cohort.id)
        self.assertIsNotNone(cohort_data["last_error_message"])
        self.assertIn("too much memory", cohort_data["last_error_message"].lower())

    def test_cohort_last_error_message_none_when_successful(self):
        """Test that successful cohorts return None for last_error_message"""
        from products.cohorts.backend.models.calculation_history import CohortCalculationHistory

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
        )

        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now(),
            finished_at=timezone.now(),
            count=100,
            error=None,
            error_code=None,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.json()["last_error_message"])

    def test_cohort_last_error_message_uses_most_recent_failure(self):
        """Test that only the most recent failed calculation's error is returned"""
        from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
        from products.cohorts.backend.models.util import CohortErrorCode

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            errors_calculating=1,
        )

        # Older failure - timeout
        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now() - timedelta(hours=2),
            finished_at=timezone.now() - timedelta(hours=2),
            error="Timeout",
            error_code=CohortErrorCode.TIMEOUT,
        )

        # Newer failure - memory limit (should be returned)
        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now() - timedelta(hours=1),
            finished_at=timezone.now() - timedelta(hours=1),
            error="Memory limit exceeded",
            error_code=CohortErrorCode.MEMORY_LIMIT,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("too much memory", response.json()["last_error_message"].lower())

    @parameterized.expand(
        [
            ("non_numeric_limit", "limit=abc"),
            ("limit_over_max", "limit=501"),
            ("non_numeric_offset", "offset=abc"),
            ("negative_offset", "offset=-1"),
        ]
    )
    def test_calculation_history_rejects_bad_paging_params(self, _name: str, query: str) -> None:
        cohort = Cohort.objects.create(team=self.team, name="Test Cohort")

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/calculation_history/?{query}")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_calculation_history_returns_recorded_queries(self) -> None:
        cohort = Cohort.objects.create(team=self.team, name="Test Cohort")
        recorded_queries = [{"query": "SELECT 1", "query_id": "q-1", "query_ms": 12}]
        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now() - timedelta(hours=1),
            queries=recorded_queries,
        )
        CohortCalculationHistory.objects.create(
            cohort=cohort, team=self.team, filters={}, started_at=timezone.now() - timedelta(hours=2), queries=None
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/calculation_history/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["queries"] for row in response.json()["results"]], [recorded_queries, None])

    def test_cohort_last_error_message_clears_after_subsequent_success(self):
        """Test that a subsequent completed successful calculation clears last_error_message in detail, list, and fallback paths"""
        from posthog.api.cohort import CohortSerializer

        from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
        from products.cohorts.backend.models.util import CohortErrorCode

        cohort = Cohort.objects.create(
            team=self.team,
            name="Recovered Static Cohort",
            is_static=True,
            errors_calculating=0,
        )

        # Older failed calculation
        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now() - timedelta(hours=2),
            finished_at=timezone.now() - timedelta(hours=2),
            error="This cohort's query has an issue and could not be completed.",
            error_code=CohortErrorCode.UNKNOWN,
        )

        # Newer successful calculation
        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now() - timedelta(hours=1),
            finished_at=timezone.now() - timedelta(hours=1),
            count=468,
            error=None,
            error_code=None,
        )

        detail_response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}")
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertIsNone(detail_response.json()["last_error_message"])

        list_response = self.client.get(f"/api/projects/{self.team.id}/cohorts/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        cohort_data = next(c for c in list_response.json()["results"] if c["id"] == cohort.id)
        self.assertIsNone(cohort_data["last_error_message"])

        # Also verify the unannotated fallback path on CohortSerializer directly
        fresh_cohort = Cohort.objects.get(pk=cohort.pk)
        self.assertFalse(hasattr(fresh_cohort, "last_error_code"))
        self.assertIsNone(CohortSerializer().get_last_error_message(fresh_cohort))

    def test_cohort_last_error_message_preserved_while_retry_in_flight(self):
        """Test that an in-flight retry (finished_at=None) does not prematurely clear the last completed error"""
        from posthog.api.cohort import CohortSerializer

        from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
        from products.cohorts.backend.models.util import CohortErrorCode

        cohort = Cohort.objects.create(
            team=self.team,
            name="Retrying Cohort",
            errors_calculating=1,
        )

        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now() - timedelta(minutes=10),
            finished_at=timezone.now() - timedelta(minutes=9),
            error="Timeout",
            error_code=CohortErrorCode.TIMEOUT,
        )

        # In-flight retry has started_at > previous failure, but finished_at is still None
        CohortCalculationHistory.objects.create(
            cohort=cohort,
            team=self.team,
            filters={},
            started_at=timezone.now() - timedelta(minutes=1),
            finished_at=None,
            error=None,
            error_code=None,
        )

        detail_response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}")
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(detail_response.json()["last_error_message"])
        self.assertIn("taking too long", detail_response.json()["last_error_message"].lower())

        fresh_cohort = Cohort.objects.get(pk=cohort.pk)
        self.assertIn("taking too long", (CohortSerializer().get_last_error_message(fresh_cohort) or "").lower())


class TestCohortUsedIn(ClickhouseTestMixin, APIBaseTest):
    def _create_flag_referencing_cohort_transitively(self) -> tuple[int, int]:
        # Cohort B references cohort A; the flag references only cohort B directly.
        # Returns (cohort_a_id, cohort_b_id).
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Cohort A", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_a_id = response.json()["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "Cohort B",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [{"type": "OR", "values": [{"type": "cohort", "key": "id", "value": cohort_a_id}]}],
                    }
                },
            },
        )
        cohort_b_id = response.json()["id"]

        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_b_id, "type": "cohort"}]}]},
            name="Transitive Flag",
            key="transitive-flag",
            created_by=self.user,
            active=True,
        )
        return cohort_a_id, cohort_b_id

    def _create_flag_referencing_cohort_through_static_snapshot(self) -> tuple[int, int]:
        def cohort_filter(cohort_id: int) -> dict[str, Any]:
            return {"key": "id", "value": cohort_id, "type": "cohort"}

        def filters_for(prop: dict[str, Any]) -> dict[str, Any]:
            return {"properties": {"type": "OR", "values": [prop]}}

        source_cohort = Cohort.objects.create(
            team=self.team,
            name="Source cohort",
            filters=filters_for({"key": "$some_prop", "value": "something", "type": "person", "operator": "exact"}),
        )
        static_snapshot_cohort = Cohort.objects.create(
            team=self.team,
            name="Static snapshot cohort",
            is_static=True,
            filters=filters_for(cohort_filter(source_cohort.pk)),
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [cohort_filter(static_snapshot_cohort.pk)]}]},
            name="Static snapshot flag",
            key="static-snapshot-flag",
            created_by=self.user,
            active=True,
        )
        return source_cohort.pk, static_snapshot_cohort.pk

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_returns_feature_flags(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Target Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]},
            name="My Flag",
            key="my-flag",
            created_by=self.user,
            active=True,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(len(data["feature_flags"]["results"]), 1)
        self.assertEqual(data["feature_flags"]["total"], 1)
        self.assertFalse(data["feature_flags"]["has_more"])
        self.assertEqual(data["feature_flags"]["results"][0]["key"], "my-flag")
        self.assertEqual(data["feature_flags"]["results"][0]["name"], "My Flag")
        self.assertFalse(data["feature_flags"]["results"][0]["archived"])
        self.assertEqual(data["insights"], {"results": [], "total": 0, "has_more": False, "hidden": 0})
        self.assertEqual(data["cohorts"], {"results": [], "total": 0, "has_more": False, "hidden": 0})
        self.assertEqual(data["test_account_filters"], {"results": [], "total": 0, "has_more": False})

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_returns_empty_when_not_referenced(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Lonely Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data["feature_flags"], {"results": [], "total": 0, "has_more": False, "hidden": 0})
        self.assertEqual(data["insights"], {"results": [], "total": 0, "has_more": False, "hidden": 0})
        self.assertEqual(data["cohorts"], {"results": [], "total": 0, "has_more": False, "hidden": 0})
        self.assertEqual(data["test_account_filters"], {"results": [], "total": 0, "has_more": False})
        self.assertEqual(data["experiments"], {"results": [], "total": 0, "has_more": False, "hidden": 0})

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_includes_inactive_and_archived_flags(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Target Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        filters = {"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]}
        FeatureFlag.objects.create(
            team=self.team,
            filters=filters,
            name="Inactive Flag",
            key="inactive-flag",
            created_by=self.user,
            active=False,
        )
        FeatureFlag.objects.create(
            team=self.team,
            filters=filters,
            name="Archived Flag",
            key="archived-flag",
            created_by=self.user,
            active=False,
            archived=True,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flags = response.json()["feature_flags"]["results"]
        self.assertEqual(
            [(flag["key"], flag["archived"]) for flag in flags],
            [("inactive-flag", False), ("archived-flag", True)],
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_returns_environments_using_cohort_in_test_account_filters(
        self, patch_calculate_cohort, patch_capture
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Target Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]
        other_cohort = Cohort.objects.create(team=self.team, name="Other Cohort")

        self.team.test_account_filters = [{"key": "id", "value": cohort_id, "type": "cohort"}]
        self.team.save()
        sibling = Team.objects.create(organization=self.organization, project=self.team.project, name="Staging")
        sibling.test_account_filters = [{"key": "id", "value": cohort_id, "type": "cohort"}]
        sibling.save()
        unrelated = Team.objects.create(organization=self.organization, project=self.team.project, name="Unrelated")
        unrelated.test_account_filters = [{"key": "id", "value": other_cohort.pk, "type": "cohort"}]
        unrelated.save()

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        block = response.json()["test_account_filters"]
        self.assertEqual(block["total"], 2)
        self.assertFalse(block["has_more"])
        self.assertEqual(
            sorted(environment["id"] for environment in block["results"]), sorted([self.team.id, sibling.id])
        )
        self.assertIn("Staging", [environment["name"] for environment in block["results"]])

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_returns_flags_referencing_cohort_transitively(self, patch_calculate_cohort, patch_capture):
        # The flag references only cohort B directly; it must still show up for cohort A.
        cohort_a_id, _ = self._create_flag_referencing_cohort_transitively()

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_a_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flags = response.json()["feature_flags"]["results"]
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["key"], "transitive-flag")

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_excludes_flags_behind_static_snapshot(self, patch_calculate_cohort, patch_capture):
        source_cohort_id, _ = self._create_flag_referencing_cohort_through_static_snapshot()

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{source_cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["feature_flags"], {"results": [], "total": 0, "has_more": False, "hidden": 0})

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_excludes_flags_referencing_a_different_cohort(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Target Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        target_id = response.json()["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Other Cohort", "groups": [{"properties": {"team_id": 6}}]},
        )
        other_id = response.json()["id"]

        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": target_id, "type": "cohort"}]}]},
            name="Matching Flag",
            key="matching-flag",
            created_by=self.user,
            active=True,
        )
        # This flag passes the any-cohort pre-filter but must be dropped by the expansion.
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": other_id, "type": "cohort"}]}]},
            name="Other Flag",
            key="other-cohort-flag",
            created_by=self.user,
            active=True,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{target_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flags = response.json()["feature_flags"]
        self.assertEqual([flag["key"] for flag in flags["results"]], ["matching-flag"])
        self.assertEqual(flags["total"], 1)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_returns_flags_for_soft_deleted_cohort(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Doomed Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        # An archived flag does not block deletion. The used_in endpoint still lists it.
        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]},
            name="Lingering Flag",
            key="lingering-flag",
            created_by=self.user,
            active=False,
            archived=True,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}",
            data={"deleted": True},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flags = response.json()["feature_flags"]
        self.assertEqual([flag["key"] for flag in flags["results"]], ["lingering-flag"])
        self.assertEqual(flags["total"], 1)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_excludes_flag_through_soft_deleted_intermediate_cohort(
        self, patch_calculate_cohort, patch_capture
    ):
        # Flag → cohort B → cohort A. Soft-deleting B breaks the B→A hop, so the flag drops
        # out of A's used_in. Pins the cache-seeding behavior, which matches master.
        cohort_a_id, cohort_b_id = self._create_flag_referencing_cohort_transitively()

        # Soft-delete the intermediate directly: the API delete guard would block it because
        # the active flag references B.
        Cohort.objects.filter(id=cohort_b_id).update(deleted=True)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_a_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flags = response.json()["feature_flags"]
        self.assertEqual(flags["results"], [])
        self.assertEqual(flags["total"], 0)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_returns_dependent_cohorts(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Inner Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        inner_cohort_id = response.json()["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={
                "name": "Outer Cohort",
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "OR",
                                "values": [{"type": "cohort", "key": "id", "value": inner_cohort_id}],
                            }
                        ],
                    }
                },
            },
        )
        outer_cohort_id = response.json()["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{inner_cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertEqual(data["cohorts"]["total"], 1)
        self.assertFalse(data["cohorts"]["has_more"])
        self.assertEqual(len(data["cohorts"]["results"]), 1)
        self.assertEqual(data["cohorts"]["results"][0]["id"], outer_cohort_id)
        self.assertEqual(data["cohorts"]["results"][0]["name"], "Outer Cohort")

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_includes_insight_via_jsonb_path(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Target Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        insight = Insight.objects.create(
            team=self.team,
            name="Insight Referencing Cohort",
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "EventsQuery",
                    "select": ["*"],
                    "properties": [{"type": "cohort", "key": "id", "value": cohort_id}],
                },
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["insights"]["total"], 1)
        self.assertEqual(len(data["insights"]["results"]), 1)
        self.assertEqual(data["insights"]["results"][0]["id"], insight.id)
        self.assertEqual(data["insights"]["results"][0]["name"], "Insight Referencing Cohort")

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_includes_insight_via_breakdown(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Breakdown Target Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        insight = Insight.objects.create(
            team=self.team,
            name="Insight With Cohort Breakdown",
            # `get_insights_using_cohort` matches `source.breakdownFilter` by JSON path and never
            # reads the query kind, so the fixture carries only the path the predicate walks.
            query={
                "kind": "InsightVizNode",
                "source": {"breakdownFilter": {"breakdown_type": "cohort", "breakdown": [cohort_id]}},
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["insights"]["total"], 1)
        self.assertEqual(len(data["insights"]["results"]), 1)
        self.assertEqual(data["insights"]["results"][0]["id"], insight.id)

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_falls_back_to_derived_name_then_unnamed(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Naming Target", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]
        cohort_query = {
            "kind": "DataTableNode",
            "source": {
                "kind": "EventsQuery",
                "select": ["*"],
                "properties": [{"type": "cohort", "key": "id", "value": cohort_id}],
            },
        }

        Insight.objects.create(team=self.team, name="Has Name", query=cohort_query)
        Insight.objects.create(team=self.team, name="", derived_name="Falls Back", query=cohort_query)
        Insight.objects.create(team=self.team, name="", derived_name="", query=cohort_query)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        names = sorted(r["name"] for r in response.json()["insights"]["results"])
        self.assertEqual(names, ["Falls Back", "Has Name", "Unnamed"])

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_truncates_insights_with_has_more_signal(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Many Refs Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]
        cohort_query = {
            "kind": "DataTableNode",
            "source": {
                "kind": "EventsQuery",
                "select": ["*"],
                "properties": [{"type": "cohort", "key": "id", "value": cohort_id}],
            },
        }

        for i in range(COHORT_USED_IN_PAGE_SIZE + 1):
            Insight.objects.create(team=self.team, name=f"Insight {i}", query=cohort_query)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        block = response.json()["insights"]
        self.assertEqual(len(block["results"]), COHORT_USED_IN_PAGE_SIZE)
        self.assertEqual(block["total"], COHORT_USED_IN_PAGE_SIZE + 1)
        self.assertTrue(block["has_more"])

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_truncates_cohorts_with_has_more_signal(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Inner Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        inner_cohort_id = response.json()["id"]
        dependent_filters = {
            "properties": {
                "type": "OR",
                "values": [{"type": "OR", "values": [{"type": "cohort", "key": "id", "value": inner_cohort_id}]}],
            }
        }

        for i in range(COHORT_USED_IN_PAGE_SIZE + 1):
            Cohort.objects.create(team=self.team, name=f"Dependent {i}", filters=dependent_filters)

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{inner_cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        block = response.json()["cohorts"]
        self.assertEqual(len(block["results"]), COHORT_USED_IN_PAGE_SIZE)
        self.assertEqual(block["total"], COHORT_USED_IN_PAGE_SIZE + 1)
        self.assertTrue(block["has_more"])

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_falls_back_to_unnamed_for_blank_cohort_name(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Inner Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        inner_cohort_id = response.json()["id"]

        Cohort.objects.create(
            team=self.team,
            name="",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"type": "cohort", "key": "id", "value": inner_cohort_id}]}],
                }
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{inner_cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["cohorts"]["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["name"], "Unnamed")

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_excludes_insights_from_sibling_teams(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Target Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        other_team = Team.objects.create(organization=self.organization, project=self.team.project, name="Sibling Team")
        Insight.objects.create(
            team=other_team,
            name="Sibling Insight",
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "EventsQuery",
                    "select": ["*"],
                    "properties": [{"type": "cohort", "key": "id", "value": cohort_id}],
                },
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["insights"], {"results": [], "total": 0, "has_more": False, "hidden": 0})

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_excludes_references_from_other_projects(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Target Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        _, _, other_team, other_user, _ = setup_test_organization_team_and_user(
            "Other Org", "other-token", "other-org-user@example.com", "password123"
        )
        FeatureFlag.objects.create(
            team=other_team,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]},
            name="Other Project Flag",
            key="other-project-flag",
            created_by=other_user,
            active=True,
        )
        Cohort.objects.create(
            team=other_team,
            name="Other Project Cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"type": "cohort", "key": "id", "value": cohort_id}]}],
                }
            },
        )
        other_flag = FeatureFlag.objects.create(team=other_team, key="other-project-experiment-flag")
        create_experiment(
            team_id=other_team.id,
            feature_flag_id=other_flag.id,
            name="Other project experiment",
            metrics=[
                {
                    "kind": "ExperimentMetric",
                    "metric_type": "mean",
                    "source": {
                        "kind": "EventsNode",
                        "event": "purchase",
                        "properties": [{"key": "id", "type": "cohort", "value": cohort_id}],
                    },
                }
            ],
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["feature_flags"], {"results": [], "total": 0, "has_more": False, "hidden": 0})
        self.assertEqual(data["cohorts"], {"results": [], "total": 0, "has_more": False, "hidden": 0})
        self.assertEqual(data["experiments"], {"results": [], "total": 0, "has_more": False, "hidden": 0})

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_truncates_flags_with_has_more_signal(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Many Flags Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        for i in range(COHORT_USED_IN_PAGE_SIZE + 1):
            FeatureFlag.objects.create(
                team=self.team,
                filters={"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]},
                name=f"Flag {i}",
                key=f"flag-{i}",
                created_by=self.user,
                active=True,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        block = response.json()["feature_flags"]
        self.assertEqual(len(block["results"]), COHORT_USED_IN_PAGE_SIZE)
        self.assertEqual(block["total"], COHORT_USED_IN_PAGE_SIZE + 1)
        self.assertTrue(block["has_more"])

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_keeps_blocking_flags_when_truncating(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Many Flags Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        flag_filters = {"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]}
        for i in range(COHORT_USED_IN_PAGE_SIZE):
            FeatureFlag.objects.create(
                team=self.team,
                filters=flag_filters,
                name=f"Archived flag {i}",
                key=f"archived-flag-{i}",
                created_by=self.user,
                active=False,
                archived=True,
            )
        # Created last, so it has the highest id and only survives truncation if blocking flags sort first.
        FeatureFlag.objects.create(
            team=self.team,
            filters=flag_filters,
            name="Paused flag",
            key="paused-flag",
            created_by=self.user,
            active=False,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        block = response.json()["feature_flags"]
        self.assertEqual(len(block["results"]), COHORT_USED_IN_PAGE_SIZE)
        self.assertEqual(block["results"][0]["key"], "paused-flag")

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_deletion_protection_names_unnamed_dependent_cohorts(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Base Cohort", "groups": [{"properties": {"team_id": 5}}]},
        )
        base_cohort_id = response.json()["id"]

        Cohort.objects.create(
            team=self.team,
            name=None,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [{"type": "cohort", "key": "id", "value": base_cohort_id}],
                }
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{base_cohort_id}",
            data={"deleted": True},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This cohort is used as criteria in 1 other cohort(s): Unnamed",
            response.json()["detail"],
        )

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_used_in_excludes_soft_deleted_flags(self, patch_calculate_cohort, patch_capture):
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts",
            data={"name": "Cohort For Deleted Flag", "groups": [{"properties": {"team_id": 5}}]},
        )
        cohort_id = response.json()["id"]

        FeatureFlag.objects.create(
            team=self.team,
            filters={"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]},
            name="Soft Deleted Flag",
            key="deleted-flag",
            created_by=self.user,
            active=True,
            deleted=True,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/used_in")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["feature_flags"], {"results": [], "total": 0, "has_more": False, "hidden": 0})

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_deletion_protection_blocks_on_transitively_referencing_flag(self, patch_calculate_cohort, patch_capture):
        # The flag references only cohort B directly; deleting cohort A must still be blocked.
        cohort_a_id, _ = self._create_flag_referencing_cohort_transitively()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_a_id}",
            data={"deleted": True},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Transitive Flag", response.json()["detail"])

    @patch("posthog.api.cohort.report_user_action")
    @patch("posthog.tasks.calculate_cohort.calculate_cohort_ch.delay")
    def test_deletion_protection_ignores_flags_behind_static_snapshot(self, patch_calculate_cohort, patch_capture):
        source_cohort_id, _ = self._create_flag_referencing_cohort_through_static_snapshot()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{source_cohort_id}",
            data={"deleted": True},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn("Static snapshot flag", response.json()["detail"])
        self.assertIn(
            "This cohort is used as criteria in 1 other cohort(s): Static snapshot cohort",
            response.json()["detail"],
        )


class TestCalculateCohortCommand(APIBaseTest):
    def test_calculate_cohort_command_success(self):
        # Create a test cohort
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort 1",
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
        )
        # Call the command
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        with patch("posthog.management.commands.calculate_cohort.calculate_cohort_ch") as mock_calculate_cohort:
            call_command("calculate_cohort", cohort_id=cohort.id, stdout=out)
            # Verify the cohort is calculated
            cohort.refresh_from_db()
            mock_calculate_cohort.assert_called_once_with(cohort.id, cohort.pending_version, None)
            self.assertFalse(cohort.is_calculating)
            self.assertIn(f"Successfully calculated cohort {cohort.id}", out.getvalue())

    def test_calculate_cohort_command_error(self):
        # Create a test cohort
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort 2",
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
        )
        # Call the command
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        with patch(
            "posthog.management.commands.calculate_cohort.calculate_cohort_ch",
            side_effect=Exception("Test error 2"),
        ) as mock_calculate_cohort:
            call_command("calculate_cohort", cohort_id=cohort.id, stdout=out)
            # Verify the error was handled
            cohort.refresh_from_db()
            mock_calculate_cohort.assert_called_once_with(cohort.id, cohort.pending_version, None)
            self.assertFalse(cohort.is_calculating)
            output = out.getvalue()
            self.assertIn("Error calculating cohort: Test error 2", output)
            self.assertIn("Full traceback:", output)
            self.assertIn("Exception: Test error 2", output)


def create_cohort(client: Client, team_id: int, name: str, groups: list[dict[str, Any]]):
    with patch("django.db.transaction.on_commit", side_effect=lambda func: func()):
        return client.post(
            f"/api/projects/{team_id}/cohorts",
            {"name": name, "groups": json.dumps(groups)},
        )


def create_cohort_ok(client: Client, team_id: int, name: str, groups: list[dict[str, Any]]):
    response = create_cohort(client=client, team_id=team_id, name=name, groups=groups)
    assert response.status_code == 201, response.content
    return response.json()


class TestCohortTypeIntegration(APIBaseTest):
    """Test cohort type determination in API endpoints"""

    def test_update_cohort_preserves_type_on_unrelated_changes(self):
        """Updating unrelated fields should not change cohort_type"""

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            cohort_type=CohortType.BEHAVIORAL,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "key": "$pageview",
                                    "type": "behavioral",
                                    "value": BehavioralPropertyType.PERFORMED_EVENT,
                                    "negation": False,
                                    "event_type": "events",
                                    "time_value": "30",
                                    "time_interval": "day",
                                }
                            ],
                        }
                    ],
                }
            },
        )

        # Update only the name (unrelated to type)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/",
            {"name": "Updated Name"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        cohort.refresh_from_db()
        self.assertEqual(cohort.cohort_type, CohortType.BEHAVIORAL)  # Should remain unchanged
        self.assertEqual(response.data["cohort_type"], CohortType.BEHAVIORAL)

    def _create_realtime_cohort(self) -> int:
        filters = {
            "properties": {
                "type": "AND",
                "values": [{"type": "person", "key": "email", "operator": "icontains", "value": "@posthog.com"}],
            }
        }
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/", {"name": "Realtime", "filters": filters}, format="json"
        )
        assert response.status_code == 201, response.data
        assert response.data["cohort_type"] == CohortType.REALTIME
        return response.data["id"]

    def _create_workflow_using_cohort(self, cohort_id: int, usage: str, status: str) -> str:
        if usage == "trigger":
            action = {"id": "trigger_node", "type": "trigger", "config": {"type": "cohort", "cohort_id": cohort_id}}
        else:
            filter_type = "precalculated-cohort" if usage == "branch_precalculated" else "cohort"
            condition = {"filters": {"properties": [{"key": "id", "type": filter_type, "value": cohort_id}]}}
            action = {"id": "branch", "type": "conditional_branch", "config": {"conditions": [condition]}}
        return create_workflow_for_test(
            team_id=self.team.id, name=f"Workflow {usage}", status=status, actions=[action]
        ).id

    @parameterized.expand(
        [
            ("active_trigger", "trigger", "active", 400),
            ("active_branch", "branch", "active", 400),
            ("active_branch_precalculated", "branch_precalculated", "active", 400),
            ("draft_trigger", "trigger", "draft", 200),
        ]
    )
    def test_delete_cohort_is_blocked_by_active_workflows_using_it(self, _name, usage, workflow_status, expected):
        cohort_id = self._create_realtime_cohort()
        self._create_workflow_using_cohort(cohort_id, usage, workflow_status)

        response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort_id}", {"deleted": True})

        assert response.status_code == expected, response.json()
        if expected == 400:
            assert f"used in 1 active workflow(s): Workflow {usage}" in response.json()["detail"]
            assert response.json()["code"] == "cohort_used_by_workflows"

    @parameterized.expand(
        [
            ("without_workflow_read", ["cohort:write"], False),
            ("with_workflow_read", ["cohort:write", "hog_flow:read"], True),
        ]
    )
    def test_blocked_delete_names_workflows_only_for_workflow_readers(self, _name, scopes, names_shown):
        cohort_id = self._create_realtime_cohort()
        self._create_workflow_using_cohort(cohort_id, "trigger", "active")
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}", {"deleted": True}, HTTP_AUTHORIZATION=f"Bearer {key}"
        )

        assert response.status_code == 400, response.json()
        assert "used in 1 active workflow(s)" in response.json()["detail"]
        assert ("Workflow trigger" in response.json()["detail"]) == names_shown

    def test_blocked_delete_hides_names_of_workflows_the_member_cannot_view(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        cohort_id = self._create_realtime_cohort()
        hidden_id = self._create_workflow_using_cohort(cohort_id, "trigger", "active")
        self._create_workflow_using_cohort(cohort_id, "branch", "active")
        AccessControl.objects.create(
            team=self.team,
            resource="hog_flow",
            resource_id=hidden_id,
            access_level="none",
            organization_member=self.organization_membership,
        )

        response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort_id}", {"deleted": True})

        assert response.status_code == 400, response.json()
        assert "used in 2 active workflow(s): Workflow branch and 1 more." in response.json()["detail"]
        assert "Workflow trigger" not in response.json()["detail"]

    @parameterized.expand([("used_in", "workflows"), ("blocking_workflows", None)])
    def test_lists_viewable_workflows_relying_on_the_cohort(self, path, key):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        cohort_id = self._create_realtime_cohort()
        hidden_id = self._create_workflow_using_cohort(cohort_id, "trigger", "active")
        visible_ids = {
            self._create_workflow_using_cohort(cohort_id, "branch", "active"),
            self._create_workflow_using_cohort(cohort_id, "branch_precalculated", "active"),
        }
        self._create_workflow_using_cohort(cohort_id, "branch", "draft")
        AccessControl.objects.create(
            team=self.team,
            resource="hog_flow",
            resource_id=hidden_id,
            access_level="none",
            organization_member=self.organization_membership,
        )

        with patch("posthog.api.cohort.COHORT_USED_IN_PAGE_SIZE", 1):
            response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort_id}/{path}/")

        assert response.status_code == 200, response.json()
        workflows = response.json()[key] if key else response.json()
        assert [workflow["id"] for workflow in workflows["results"]] in [[visible_id] for visible_id in visible_ids]
        assert {key: workflows[key] for key in ("total", "hidden", "has_more")} == {
            "total": 3,
            "hidden": 1,
            "has_more": True,
        }

    def test_edit_that_stops_realtime_is_blocked_by_active_workflows_using_it(self):
        cohort_id = self._create_realtime_cohort()
        self._create_workflow_using_cohort(cohort_id, "trigger", "active")
        filters = {
            "properties": {
                "type": "AND",
                "values": [{"type": "person", "key": "email", "operator": "icontains", "value": "@posthog.com"}],
            },
            "filterTestAccounts": True,
        }

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}", {"filters": filters}, format="json"
        )

        assert response.status_code == 400, response.json()
        assert "stops the cohort updating in real time" in response.json()["detail"]
        assert response.json()["code"] == "cohort_used_by_workflows"
        assert Cohort.objects.get(id=cohort_id).cohort_type == CohortType.REALTIME

    @parameterized.expand(
        [
            ("criteria_change", "active", {"value": "@example.com"}, 400),
            ("criteria_change_to_an_equal_looking_number", "active", {"stored_value": 1, "value": 1.0}, 400),
            ("criteria_change_with_draft_workflow", "draft", {"value": "@example.com"}, 200),
            ("rename", "active", {"name": "Renamed"}, 200),
            ("rename_resending_the_same_criteria", "active", {"name": "Renamed", "value": "@posthog.com"}, 200),
            (
                "rename_resending_the_same_criteria_regrouped",
                "active",
                {"name": "Renamed", "value": "@posthog.com", "regrouped": "AND"},
                200,
            ),
            (
                "rename_resending_the_same_criteria_in_an_or_group",
                "active",
                {"name": "Renamed", "value": "@posthog.com", "regrouped": "OR"},
                200,
            ),
            (
                "rename_resending_the_same_criteria_stored_without_negation",
                "active",
                {"name": "Renamed", "value": "@posthog.com", "stored_without_negation": True},
                200,
            ),
        ]
    )
    def test_criteria_edit_is_blocked_by_active_workflows_using_it(self, _name, status, change, expected_status):
        cohort_id = self._create_realtime_cohort()
        self._create_workflow_using_cohort(cohort_id, "trigger", status)
        if "stored_value" in change or change.get("stored_without_negation"):
            stored_filters = Cohort.objects.get(id=cohort_id).filters
            assert stored_filters is not None
            if "stored_value" in change:
                stored_filters["properties"]["values"][0]["value"] = change["stored_value"]
            if change.get("stored_without_negation"):
                stored_filters["properties"]["values"][0].pop("negation", None)
            Cohort.objects.filter(id=cohort_id).update(filters=stored_filters)
        payload: dict[str, Any] = {
            key: value
            for key, value in change.items()
            if key not in ("value", "regrouped", "stored_value", "stored_without_negation")
        }
        if "value" in change:
            condition = {"type": "person", "key": "email", "operator": "icontains", "value": change["value"]}
            if change.get("regrouped"):
                condition = {"type": change["regrouped"], "values": [condition]}
            payload["filters"] = {"properties": {"type": "AND", "values": [condition]}}

        response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort_id}", payload, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == 400:
            assert (
                "Changing its criteria would send its current members through them again" in response.json()["detail"]
            )
            assert response.json()["code"] == "cohort_used_by_workflows"
            stored_filters = Cohort.objects.get(id=cohort_id).filters
            assert stored_filters is not None
            assert stored_filters["properties"]["values"][0]["value"] == change.get("stored_value", "@posthog.com")

    def test_edit_that_stops_realtime_is_blocked_by_workflows_on_a_cohort_that_includes_it(self):
        included_id = self._create_realtime_cohort()
        including_id = included_id
        for name in ("Includes realtime", "Includes that one"):
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts/",
                {
                    "name": name,
                    "filters": {
                        "properties": {
                            "type": "AND",
                            "values": [{"type": "cohort", "key": "id", "value": including_id}],
                        }
                    },
                },
                format="json",
            )
            assert response.status_code == 201, response.json()
            assert response.json()["cohort_type"] == CohortType.REALTIME
            including_id = response.json()["id"]
        self._create_workflow_using_cohort(including_id, "trigger", "active")
        filters = {
            "properties": {
                "type": "AND",
                "values": [{"type": "person", "key": "email", "operator": "icontains", "value": "@posthog.com"}],
            },
            "filterTestAccounts": True,
        }

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{included_id}", {"filters": filters}, format="json"
        )

        assert response.status_code == 400, response.json()
        assert "1 active workflow(s) rely on that: Workflow trigger." in response.json()["detail"]

    def test_cohort_type_not_set_when_not_provided(self):
        """cohort_type should remain None when not provided"""

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "Test Cohort",
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "person",
                                "key": "email",
                                "operator": "icontains",
                                "value": "@posthog.com",
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(id=response.data["id"])
        # cohort_type is auto-computed for realtime-capable filters
        self.assertEqual(cohort.cohort_type, "realtime")
        self.assertEqual(response.data["cohort_type"], "realtime")
        # condition_type is auto-computed from the filter shape, independent of realtime eligibility
        expected_condition_type = {
            "person_properties": True,
            "behavioral": False,
            "lifecycle": False,
            "cohorts": False,
        }
        self.assertEqual(cohort.condition_type, expected_condition_type)
        self.assertEqual(response.data["condition_type"], expected_condition_type)

    def test_filter_test_accounts_persists_and_forces_batch_calculation(self):
        # Forced off the realtime path because realtime bytecode can't see the injected test account filters.
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "Real users only",
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "person",
                                "key": "email",
                                "operator": "icontains",
                                "value": "@posthog.com",
                            }
                        ],
                    },
                    "filterTestAccounts": True,
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        cohort = Cohort.objects.get(id=response.data["id"])
        assert cohort.filters is not None
        self.assertIs(cohort.filters.get("filterTestAccounts"), True)
        self.assertNotEqual(cohort.cohort_type, CohortType.REALTIME)

    def test_filter_test_accounts_patch_toggles_realtime_routing(self):
        person_property_filters = {
            "type": "AND",
            "values": [{"type": "person", "key": "email", "operator": "icontains", "value": "@posthog.com"}],
        }
        create = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "Real users only", "filters": {"properties": person_property_filters}},
            format="json",
        )
        self.assertEqual(create.status_code, 201, create.data)
        cohort_id = create.data["id"]
        self.assertEqual(Cohort.objects.get(id=cohort_id).cohort_type, CohortType.REALTIME)

        turn_on = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}/",
            {"filters": {"properties": person_property_filters, "filterTestAccounts": True}},
            format="json",
        )
        self.assertEqual(turn_on.status_code, 200, turn_on.data)
        cohort = Cohort.objects.get(id=cohort_id)
        assert cohort.filters is not None
        self.assertIs(cohort.filters.get("filterTestAccounts"), True)
        self.assertNotEqual(cohort.cohort_type, CohortType.REALTIME)

        turn_off = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort_id}/",
            {"filters": {"properties": person_property_filters, "filterTestAccounts": False}},
            format="json",
        )
        self.assertEqual(turn_off.status_code, 200, turn_off.data)
        self.assertEqual(Cohort.objects.get(id=cohort_id).cohort_type, CohortType.REALTIME)

    def test_person_metadata_cohort_not_classified_realtime(self):
        """person_metadata cohorts must route to the non-realtime path: the realtime
        evaluator's person scope exposes only person.id and person.properties, not
        top-level persons-table columns."""

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "First seen after 2024",
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "person_metadata",
                                "key": "created_at",
                                "operator": "is_date_after",
                                "value": "2024-01-01",
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        cohort = Cohort.objects.get(id=response.data["id"])
        self.assertNotEqual(cohort.cohort_type, CohortType.REALTIME)

    def test_history_limit_is_judged_when_criteria_are_saved(self):
        def performed_pageview_since(start: str) -> dict:
            leaf = {
                "type": "behavioral",
                "key": "$pageview",
                "event_type": "events",
                "value": "performed_event",
                "explicit_datetime": start,
            }
            return {"properties": {"type": "AND", "values": [leaf]}}

        self.team.timezone = "Pacific/Auckland"
        self.team.save()

        # It is already 2026-11-06 in Auckland, so 2025-10-01 is 401 days back for the team and 400 in UTC.
        with time_machine.travel(datetime(2026, 11, 5, 12, 0, tzinfo=UTC), tick=False):
            create = self.client.post(
                f"/api/projects/{self.team.id}/cohorts/",
                {"name": "Viewed a page since October 2025", "filters": performed_pageview_since("2025-10-01")},
                format="json",
            )
            self.assertEqual(create.status_code, 201, create.data)
            cohort_id = create.data["id"]
            self.assertNotEqual(Cohort.objects.get(id=cohort_id).cohort_type, CohortType.REALTIME)

            shorten = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort_id}/",
                {"filters": performed_pageview_since("2025-10-02")},
                format="json",
            )
            self.assertEqual(shorten.status_code, 200, shorten.data)
            self.assertEqual(Cohort.objects.get(id=cohort_id).cohort_type, CohortType.REALTIME)

        # A day later 2025-10-02 is past the limit too, and a rename that resends the same filters keeps realtime.
        with time_machine.travel(datetime(2026, 11, 6, 12, 0, tzinfo=UTC), tick=False):
            rename = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort_id}/",
                {"name": "Renamed", "filters": performed_pageview_since("2025-10-02")},
                format="json",
            )
            self.assertEqual(rename.status_code, 200, rename.data)
            self.assertEqual(Cohort.objects.get(id=cohort_id).cohort_type, CohortType.REALTIME)

            lengthen = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort_id}/",
                {"filters": performed_pageview_since("2025-09-01")},
                format="json",
            )
            self.assertEqual(lengthen.status_code, 200, lengthen.data)
            self.assertNotEqual(Cohort.objects.get(id=cohort_id).cohort_type, CohortType.REALTIME)

    def test_api_response_includes_cohort_type(self):
        """API responses should include the cohort_type and condition_type fields"""

        # condition_type is intentionally not passed here: it's derived from filters on
        # save (even for a direct ORM create, not just through the API serializer).
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            cohort_type=CohortType.BEHAVIORAL,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "key": "$pageview",
                                    "type": "behavioral",
                                    "value": BehavioralPropertyType.PERFORMED_EVENT,
                                    "negation": False,
                                    "event_type": "events",
                                    "time_value": "30",
                                    "time_interval": "day",
                                }
                            ],
                        }
                    ],
                }
            },
        )

        # Test GET request
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/")

        self.assertEqual(response.status_code, 200)
        self.assertIn("cohort_type", response.data)
        self.assertEqual(response.data["cohort_type"], CohortType.BEHAVIORAL)
        self.assertIn("condition_type", response.data)
        expected_condition_type = {
            "person_properties": False,
            "behavioral": True,
            "lifecycle": False,
            "cohorts": False,
        }
        self.assertEqual(response.data["condition_type"], expected_condition_type)

        # Test LIST request
        response = self.client.get(f"/api/projects/{self.team.id}/cohorts/")

        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(len(response.data["results"]), 1)
        cohort_data = next(c for c in response.data["results"] if c["id"] == cohort.id)
        self.assertIn("cohort_type", cohort_data)
        self.assertEqual(cohort_data["cohort_type"], CohortType.BEHAVIORAL)
        self.assertIn("condition_type", cohort_data)
        self.assertEqual(cohort_data["condition_type"], expected_condition_type)

    def test_explicit_cohort_type_validation_success(self):
        """Should accept valid explicit cohort types"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "Test Cohort",
                "cohort_type": CohortType.BEHAVIORAL,
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": BehavioralPropertyType.PERFORMED_EVENT,
                                "negation": False,
                                "event_type": "events",
                                "time_value": "30",
                                "time_interval": "day",
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(id=response.data["id"])
        # cohort_type is auto-computed and stored as 'realtime'
        self.assertEqual(cohort.cohort_type, "realtime")
        self.assertEqual(response.data["cohort_type"], "realtime")

    def test_explicit_cohort_type_validation_failure(self):
        """Should reject mismatched explicit cohort types"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "Test Cohort",
                "cohort_type": CohortType.PERSON_PROPERTY,  # Wrong type for behavioral filters
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": BehavioralPropertyType.PERFORMED_EVENT,
                                "negation": False,
                                "event_type": "events",
                                "time_value": "30",
                                "time_interval": "day",
                            }
                        ],
                    }
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("does not match the filters", str(response.data))
        self.assertIn("Expected type: 'behavioral'", str(response.data))

    def test_explicit_cohort_type_update_validation(self):
        """Should validate explicit cohort type matches filters on updates"""
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "person",
                            "key": "email",
                            "operator": "icontains",
                            "value": "@posthog.com",
                        }
                    ],
                }
            },
        )

        # Invalid update - wrong type for existing filters
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/",
            {"cohort_type": CohortType.BEHAVIORAL},  # Wrong - filters are person_property
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("does not match the filters", str(response.data))
        self.assertIn("Expected type: 'person_property'", str(response.data))

        # Valid update - correct type for existing filters
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/",
            {"cohort_type": CohortType.PERSON_PROPERTY},  # Correct type
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        cohort.refresh_from_db()
        self.assertEqual(cohort.cohort_type, CohortType.PERSON_PROPERTY)

        # Update both filters and type together
        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/",
            {
                "cohort_type": CohortType.BEHAVIORAL,  # Now matches the new behavioral filters
                "filters": {
                    "properties": {
                        "type": "AND",
                        "values": [
                            {
                                "key": "$pageview",
                                "type": "behavioral",
                                "value": BehavioralPropertyType.PERFORMED_EVENT,
                                "negation": False,
                                "event_type": "events",
                                "time_value": "30",
                                "time_interval": "day",
                            }
                        ],
                    }
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        cohort.refresh_from_db()
        # cohort_type is auto-computed and stored as 'realtime'
        self.assertEqual(cohort.cohort_type, "realtime")

    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_with_email_column_only(self, patch_calculate_cohort_from_list):
        """Test CSV upload with only email column using async task"""
        person1 = create_person(
            team=self.team,
            distinct_ids=["user123"],
            properties={"email": "john@example.com"},
        )
        person2 = create_person(
            team=self.team,
            distinct_ids=["user456"],
            properties={"email": "jane@example.com"},
        )

        csv = SimpleUploadedFile(
            "email_only.csv",
            str.encode(
                """email
john@example.com
jane@example.com
"""
            ),
            content_type="application/csv",
        )

        # pmat_email materialized column doesn't exist in the test CH schema,
        # so we mock the CH lookup to return the expected UUIDs.
        with patch.object(
            Cohort,
            "_get_uuids_for_emails_batch_ch",
            return_value=([str(person1.uuid), str(person2.uuid)], {"john@example.com", "jane@example.com"}),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts/",
                {"name": "test_email_only", "csv": csv, "is_static": True},
                format="multipart",
            )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

        # Verify specific persons are in the cohort
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_person_id_preference_over_email(self, patch_calculate_cohort_from_list):
        """Test that person_id is preferred over email when both columns are present"""
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        # Create persons with emails that would match if email was used instead
        person_with_email1 = create_person(
            team=self.team,
            distinct_ids=["email_user1"],
            properties={"email": "john@example.com"},
        )
        person_with_email2 = create_person(
            team=self.team,
            distinct_ids=["email_user2"],
            properties={"email": "jane@example.com"},
        )

        csv = SimpleUploadedFile(
            "person_id_and_email.csv",
            str.encode(
                f"""name,person_id,email
John Doe,{person1.uuid},john@example.com
Jane Smith,{person2.uuid},jane@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_person_id_over_email", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

        # Verify specific persons are in the cohort (the ones matched by person_id, not email)
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

        # Verify that persons matched by email are NOT in the cohort
        self.assertNotIn(str(person_with_email1.uuid), person_uuids_in_cohort)
        self.assertNotIn(str(person_with_email2.uuid), person_uuids_in_cohort)

    @patch(
        "posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay",
        side_effect=calculate_cohort_from_list,
    )
    def test_static_cohort_csv_upload_distinct_id_preference_over_email(self, patch_calculate_cohort_from_list):
        """Test that distinct_id is preferred over email when both columns are present"""
        person1 = create_person(team=self.team, distinct_ids=["user123"])
        person2 = create_person(team=self.team, distinct_ids=["user456"])

        # Create persons with emails that would match if email was used instead
        person_with_email1 = create_person(
            team=self.team,
            distinct_ids=["email_user1"],
            properties={"email": "john@example.com"},
        )
        person_with_email2 = create_person(
            team=self.team,
            distinct_ids=["email_user2"],
            properties={"email": "jane@example.com"},
        )

        csv = SimpleUploadedFile(
            "distinct_id_and_email.csv",
            str.encode(
                """name,distinct_id,email
John Doe,user123,john@example.com
Jane Smith,user456,jane@example.com
"""
            ),
            content_type="application/csv",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {"name": "test_distinct_id_over_email", "csv": csv, "is_static": True},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])

        # Verify the persons were actually added to the cohort
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 2)

        # Verify specific persons are in the cohort (the ones matched by distinct_id, not email)
        person_uuids_in_cohort = _cohort_member_uuids(cohort.team_id, cohort)
        self.assertIn(str(person1.uuid), person_uuids_in_cohort)
        self.assertIn(str(person2.uuid), person_uuids_in_cohort)

        # Verify that persons matched by email are NOT in the cohort
        self.assertNotIn(str(person_with_email1.uuid), person_uuids_in_cohort)
        self.assertNotIn(str(person_with_email2.uuid), person_uuids_in_cohort)

    @patch("posthog.tasks.calculate_cohort.calculate_cohort_from_list.delay", side_effect=calculate_cohort_from_list)
    def test_static_cohort_csv_upload_email_lookup_uses_clickhouse(self, patch_calculate_cohort_from_list):
        """
        CSV upload with an email column always uses the ClickHouse pmat_email
        materialized column for lookup, regardless of CSV header casing.
        """
        person = create_person(team=self.team, distinct_ids=["user_email"], properties={"email": "test@example.com"})

        csv_file = SimpleUploadedFile(
            "emails.csv",
            str.encode("email\ntest@example.com\n"),
            content_type="application/csv",
        )

        # pmat_email materialized column doesn't exist in the test CH schema,
        # so we mock the CH lookup to return the expected UUID.
        with patch.object(
            Cohort,
            "_get_uuids_for_emails_batch_ch",
            return_value=([str(person.uuid)], {"test@example.com"}),
        ) as ch_mock:
            response = self.client.post(
                f"/api/projects/{self.team.id}/cohorts/",
                {"name": "test_email_ch", "csv": csv_file, "is_static": True},
                format="multipart",
            )
            ch_mock.assert_called_once()

        self.assertEqual(response.status_code, 201)
        cohort = Cohort.objects.get(pk=response.json()["id"])
        self.assertEqual(count_cohort_members(cohort.team_id, cohort.pk), 1)
        self.assertIn(str(person.uuid), _cohort_member_uuids(cohort.team_id, cohort))

    def test_insert_users_by_email_always_uses_clickhouse(self):
        cohort = Cohort.objects.create(team=self.team, name="ch-only", is_static=True)
        with patch.object(Cohort, "_get_uuids_for_emails_batch_ch", return_value=([], set())) as ch_mock:
            cohort.insert_users_by_email(["a@example.com"], team_id=self.team.id)
        ch_mock.assert_called_once()

    @parameterized.expand(
        [
            ("lowercase", "email"),
            ("titlecase", "Email"),
            ("uppercase", "EMAIL"),
            ("none", None),
        ]
    )
    def test_email_property_key_is_accepted_and_always_routes_to_clickhouse(self, _name, email_property_key):
        cohort = Cohort.objects.create(team=self.team, name="key-compat", is_static=True)
        with patch.object(Cohort, "_get_uuids_for_emails_batch_ch", return_value=([], set())) as ch_mock:
            cohort.insert_users_by_email(["a@example.com"], team_id=self.team.id, email_property_key=email_property_key)
        ch_mock.assert_called_once()

    @override_settings(DEBUG=False)
    def test_clickhouse_email_lookup_failure_records_error_on_cohort(self):
        cohort = Cohort.objects.create(team=self.team, name="ch-error", is_static=True)

        with patch.object(Cohort, "_get_uuids_for_emails_batch_ch", side_effect=RuntimeError("CH down")):
            cohort.insert_users_by_email(["a@example.com"], team_id=self.team.id)

        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.errors_calculating, 1)
        self.assertIsNotNone(cohort.last_error_at)
        self.assertIsNone(cohort.last_calculation)


class TestAddPersonsToStaticCohortRequestSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ("empty", {"person_ids": []}, "empty"),
            (
                "too_many",
                {"person_ids": ["not-a-uuid"] * (DEFAULT_COHORT_INSERT_BATCH_SIZE + 1)},
                "max_length",
            ),
            ("not_a_list", {"person_ids": "12345678-1234-1234-1234-123456789abc"}, "not_a_list"),
        ]
    )
    def test_rejects_unsupported_person_ids(self, _name: str, payload: dict, expected_code: str) -> None:
        serializer = AddPersonsToStaticCohortRequestSerializer(data=payload)

        assert not serializer.is_valid()
        assert serializer.errors["person_ids"][0].code == expected_code


class TestFlagCallCriterionShapeProblem(SimpleTestCase):
    @parameterized.expand(
        [
            ("last_90_days", {"time_value": 90, "time_interval": "day"}, False),
            ("last_91_days", {"time_value": 91, "time_interval": "day"}, True),
            ("relative_12_weeks", {"explicit_datetime": "-12w"}, False),
            ("relative_13_weeks", {"explicit_datetime": "-13w"}, True),
            ("relative_2_months", {"explicit_datetime": "-2m"}, False),
            ("relative_3_months", {"explicit_datetime": "-3m"}, True),
            ("relative_1_year", {"explicit_datetime": "-1y"}, True),
            ("absolute_start", {"explicit_datetime": "2026-09-01"}, True),
            (
                "explicit_datetime_wins",
                {"explicit_datetime": "-180d", "time_value": 30, "time_interval": "day"},
                True,
            ),
            ("unknown_interval", {"time_value": 30, "time_interval": "fortnight"}, True),
            ("not_performed", {"negation": True, "explicit_datetime": "-30d"}, False),
            (
                "performed_multiple_times",
                {
                    "value": "performed_event_multiple",
                    "operator": "gte",
                    "operator_value": 2,
                    "explicit_datetime": "-30d",
                },
                False,
            ),
            ("first_time", {"value": "performed_event_first_time", "explicit_datetime": "-30d"}, True),
            (
                "event_property_filter",
                {
                    "explicit_datetime": "-30d",
                    "event_filters": [{"key": "$browser", "type": "event", "value": "Chrome", "operator": "exact"}],
                },
                False,
            ),
            (
                "hogql_filter",
                {"explicit_datetime": "-30d", "event_filters": [{"key": "properties.plan = 'pro'", "type": "hogql"}]},
                True,
            ),
        ]
    )
    def test_flags_shapes_flag_evaluations_cannot_serve(self, _name: str, overrides: dict, unsupported: bool) -> None:
        criterion = Property(
            **{
                "key": "$feature_flag_called",
                "type": "behavioral",
                "value": "performed_event",
                "event_type": "events",
                **overrides,
            }
        )

        assert (flag_call_criterion_shape_problem(criterion) is not None) == unsupported


_REALTIME_BYTECODE = ["_H", 1, 32, "matched", 32, "event", 1, 1, 11]
_REALTIME_PAGEVIEW_LEAF = {
    "type": "behavioral",
    "key": "$pageview",
    "event_type": "events",
    "value": "performed_event",
    "time_value": 7,
    "time_interval": "day",
    "conditionHash": "pageview00000000",
    "bytecode": _REALTIME_BYTECODE,
}
_NEGATED_PAGEVIEW_LEAF = {**_REALTIME_PAGEVIEW_LEAF, "negation": True}
_HOURS_RANGE = {
    "value": "performed_event_multiple",
    "operator": "gte",
    "operator_value": 2,
    "explicit_datetime": "-24h",
}
_REALTIME_PERSON_LEAF = {
    "type": "person",
    "key": "email",
    "value": ["person@example.com"],
    "operator": "exact",
    "conditionHash": "email00000000000",
    "bytecode": _REALTIME_BYTECODE,
}


@override_settings(REALTIME_COHORT_DEFAULT_MAX_COHORTS=3, REALTIME_COHORT_DEFAULT_MAX_HISTORY_DAYS=14)
class TestCohortRealtimeSwitch(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        enqueue = patch("posthog.tasks.calculate_cohort.trigger_cohort_backfill_run_task.apply_async")
        enqueue.start()
        self.addCleanup(enqueue.stop)
        RealtimeCohortTeamAccess.objects.create(
            team=self.team,
            level=RealtimeCohortLevel.SERVING,
            purpose=RealtimeCohortAccessPurpose.BETA,
            save_triggers_backfill=True,
        )

    def _cohort(self, *leaves: dict, enabled: bool = False, root: str = "AND") -> Cohort:
        return Cohort.objects.create(
            team=self.team,
            name="Realtime",
            cohort_type=CohortType.REALTIME,
            realtime_enabled_at=timezone.now() if enabled else None,
            filters={"properties": {"type": root, "values": list(leaves)}},
        )

    def _switch(self, cohort: Cohort, enabled: bool) -> Any:
        return self.client.post(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/realtime/", {"enabled": enabled}, format="json"
        )

    # The `cohorts-set-realtime` MCP tool sends a token, so the switch must not need a session.
    @parameterized.expand([("session", None), ("personal_api_key", ["cohort:write"])])
    @patch("posthog.api.cohort.report_user_action")
    def test_turning_realtime_on_and_off_logs_both_changes(
        self, _name: str, key_scopes: list[str] | None, mock_report_user_action: MagicMock
    ) -> None:
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF)
        if key_scopes is not None:
            key = self.create_personal_api_key_with_scopes(key_scopes)
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")

        turned_on = self._switch(cohort, True)
        recorded_recipient = Cohort.objects.get(id=cohort.id).realtime_ready_notify_user_id
        turned_off = self._switch(cohort, False)

        assert recorded_recipient == self.user.id
        assert [(call.args[1], call.args[2]["cohort_id"]) for call in mock_report_user_action.call_args_list] == [
            ("cohort realtime enabled", cohort.pk),
            ("cohort realtime disabled", cohort.pk),
        ]

        assert (turned_on.status_code, turned_on.json()["realtime_enabled"]) == (200, True)
        assert (turned_off.status_code, turned_off.json()["realtime_enabled"]) == (200, False)
        assert turned_off.json()["realtime"]["state"] == "off"
        changes = [
            (change["before"], change["after"])
            for log in ActivityLog.objects.filter(scope="Cohort", item_id=str(cohort.id)).order_by("created_at")
            for change in (log.detail or {}).get("changes", [])
            if change["field"] == "realtime_enabled"
        ]
        assert changes == [(False, True), (True, False)]

    @parameterized.expand(
        [
            ("nothing_is_preparing_it", False, "needs_attention", ["cohort realtime retried"]),
            ("a_build_is_queued", True, "building", []),
        ]
    )
    def test_turning_on_a_cohort_that_is_on_prepares_it_again_when_nothing_is_preparing_it(
        self, _name: str, queued: bool, state_before: str, events: list[str]
    ) -> None:
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        pending_key = cohort_backfill_pending_key(cohort.id, CohortBackfillKind.BEHAVIORAL)
        self.addCleanup(get_redis_client().delete, pending_key)
        if queued:
            get_redis_client().set(pending_key, CohortBackfillTrigger.COHORT_CREATED, ex=300)
        before = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/").json()["realtime"]

        with (
            patch("posthog.api.cohort.report_user_action") as report,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._switch(cohort, True)

        after = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/").json()["realtime"]
        assert response.status_code == 200
        assert (before["state"], after["state"]) == (state_before, "building")
        assert [call.args[1] for call in report.call_args_list] == events

    @parameterized.expand(
        [
            ("flag_on_event_criteria", _REALTIME_PAGEVIEW_LEAF, "flag", "feature flag"),
            ("active_workflow", _REALTIME_PAGEVIEW_LEAF, "workflow", "active workflow"),
            ("cohort_that_is_on_includes_it", _REALTIME_PAGEVIEW_LEAF, "parent", "include this cohort"),
            ("static_cohort_that_is_on_includes_it", _REALTIME_PAGEVIEW_LEAF, "static_parent", None),
            ("daily_cohort_that_is_on_includes_it", _REALTIME_PAGEVIEW_LEAF, "daily_parent", None),
            # Flags read person criteria straight off the person, so this cohort's membership table has no reader.
            ("flag_on_person_criteria", _REALTIME_PERSON_LEAF, "flag", None),
        ]
    )
    def test_turning_off_is_refused_while_something_reads_the_cohort(
        self, _name: str, leaf: dict, reader: str, refusal: str | None
    ) -> None:
        cohort = self._cohort(leaf, enabled=True)
        reference = {"key": "id", "type": "cohort", "value": cohort.id}
        if reader == "flag":
            FeatureFlag.objects.create(
                team=self.team, key="flag", created_by=self.user, filters={"groups": [{"properties": [reference]}]}
            )
        elif reader == "workflow":
            create_workflow_for_test(
                team_id=self.team.id,
                name="Workflow",
                status="active",
                actions=[
                    {"id": "trigger_node", "type": "trigger", "config": {"type": "cohort", "cohort_id": cohort.id}}
                ],
            )
        else:
            parent = self._cohort(reference, enabled=True)
            if reader == "static_parent":
                Cohort.objects.filter(id=parent.id).update(is_static=True)
            elif reader == "daily_parent":
                Cohort.objects.filter(id=parent.id).update(cohort_type=None)

        response = self._switch(cohort, False)

        cohort.refresh_from_db()
        if refusal is None:
            assert (response.status_code, cohort.realtime_enabled) == (200, False)
        else:
            assert (response.status_code, cohort.realtime_enabled) == (400, True)
            assert refusal in response.json()["detail"]

    @parameterized.expand([("turn_on", "realtime_enabled_at"), ("finalizer_stamp", "last_backfill_events_at")])
    def test_an_update_that_read_the_cohort_before_a_concurrent_write_keeps_that_write(
        self, _name: str, field: str
    ) -> None:
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF)
        written_at = timezone.now()

        def concurrent_write(_cohort: Cohort) -> bool:
            Cohort.objects.filter(id=cohort.id).update(**{field: written_at})
            return False

        with patch("posthog.api.cohort.will_create_loops", side_effect=concurrent_write):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort.id}/", {"name": "Renamed"}, format="json"
            )

        cohort.refresh_from_db()
        assert response.status_code == 200
        assert (cohort.name, getattr(cohort, field)) == ("Renamed", written_at)

    @parameterized.expand(
        [
            ("rename", "event_criterion", {"name": "Renamed"}, {}, None, 200),
            ("rename_with_put", "event_criterion", {"name": "Renamed"}, {}, None, 200, "put"),
            ("new_description", "event_criterion", {"description": "New description"}, {}, None, 200),
            (
                "rename_that_nulls_cohort_type",
                "event_criterion",
                {"name": "Renamed"},
                {"cohort_type": None},
                None,
                200,
            ),
            ("criterion_edit", "event_criterion", {}, {}, "$pageleave", 400),
            ("rename_of_daily_cohort", "daily_event_criterion", {"name": "Renamed"}, {}, None, 400),
            (
                "rename_of_cohort_including_an_event_cohort",
                "reference_to_event_cohort",
                {"name": "Renamed"},
                {},
                None,
                200,
            ),
        ]
    )
    def test_saving_a_cohort_that_an_active_flag_uses(
        self,
        _name: str,
        criteria: str,
        fields: dict,
        sent_cohort_type: dict,
        new_event: str | None,
        expected_status: int,
        method: str = "patch",
    ) -> None:
        stamped_at = timezone.now() - timedelta(hours=1)
        editor_leaf = {**_REALTIME_PAGEVIEW_LEAF, "explicit_datetime": "-7d"}
        if criteria == "reference_to_event_cohort":
            editor_leaf = {"type": "cohort", "key": "id", "value": self._cohort(_REALTIME_PAGEVIEW_LEAF).id}
        cohort = Cohort.objects.create(
            team=self.team,
            name="Realtime",
            cohort_type=None if criteria == "daily_event_criterion" else CohortType.REALTIME,
            filters={"properties": {"type": "OR", "values": [{"type": "AND", "values": [editor_leaf]}]}},
        )
        Cohort.objects.filter(id=cohort.id).update(
            last_backfill_events_at=stamped_at, last_realtime_cohort_calculation_at=stamped_at
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="flag",
            created_by=self.user,
            filters={"groups": [{"properties": [{"key": "id", "type": "cohort", "value": cohort.id}]}]},
        )
        filters = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/").json()["filters"]
        if new_event is not None:
            filters["properties"]["values"][0]["values"][0]["key"] = new_event

        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/",
            {**fields, **sent_cohort_type, "filters": filters},
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        cohort.refresh_from_db()
        if expected_status == 400:
            assert response.json()["code"] == "behavioral_cohort_found"
            return
        assert {field: getattr(cohort, field) for field in fields} == fields
        assert (cohort.cohort_type, cohort.last_backfill_events_at, cohort.last_realtime_cohort_calculation_at) == (
            CohortType.REALTIME,
            stamped_at,
            stamped_at,
        )

    @parameterized.expand([("turns_on_what_it_includes", False), ("keeps_a_turn_off_made_during_the_edit", True)])
    def test_editing_the_criteria_of_a_cohort_that_is_on(self, _name: str, turned_off_during_the_edit: bool) -> None:
        included = self._cohort(_REALTIME_PAGEVIEW_LEAF)
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        leaf = {
            key: value for key, value in _REALTIME_PAGEVIEW_LEAF.items() if key not in ("bytecode", "conditionHash")
        }

        def concurrent_turn_off(_cohort: Cohort) -> bool:
            if turned_off_during_the_edit:
                Cohort.objects.filter(id=cohort.id).update(realtime_enabled_at=None)
            return False

        with patch("posthog.api.cohort.will_create_loops", side_effect=concurrent_turn_off):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/cohorts/{cohort.id}/",
                {
                    "filters": {
                        "properties": {
                            "type": "AND",
                            "values": [leaf, {"type": "cohort", "key": "id", "value": included.id}],
                        }
                    }
                },
                format="json",
            )

        assert response.status_code == 200, response.json()
        cohort.refresh_from_db()
        included.refresh_from_db()
        assert (cohort.realtime_enabled, included.realtime_enabled) == (
            not turned_off_during_the_edit,
            not turned_off_during_the_edit,
        )

    @parameterized.expand(
        [
            ("realtime_criteria", "performed_event", 0, True),
            ("daily_criteria", "performed_event_first_time", 0, False),
            # Every slot of the default limit is taken, so the cohort is saved with realtime off.
            ("no_slot_left", "performed_event", 3, False),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_creating_a_cohort_with_realtime_on(
        self, _name: str, behavioral_value: str, already_on: int, turned_on: bool, report_user_action: MagicMock
    ) -> None:
        for _ in range(already_on):
            self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        leaf = {
            "type": "behavioral",
            "key": "$pageview",
            "event_type": "events",
            "value": behavioral_value,
            "time_value": 7,
            "time_interval": "day",
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "New",
                "realtime_enabled": True,
                "filters": {"properties": {"type": "OR", "values": [{"type": "AND", "values": [leaf]}]}},
            },
            format="json",
        )

        assert response.status_code == 201, response.json()
        assert response.json()["realtime_enabled"] is turned_on
        created = Cohort.objects.get(id=response.json()["id"])
        assert (created.realtime_enabled, created.realtime_ready_notify_user_id) == (
            turned_on,
            self.user.id if turned_on else None,
        )
        assert self._limit_events(report_user_action) == (
            [{"limit": "cohorts", "allowed": 3, "used": 3, "source": "create"}] if already_on else []
        )

    @parameterized.expand(
        [
            ("sequence", "sequence", False, "unsupported_criteria"),
            ("action", "action", False, "action_criteria"),
            ("action_with_a_string_id", "action_with_a_string_id", False, "action_criteria"),
            ("daily_cohort_reference", "daily_cohort_reference", False, "includes_non_realtime_cohort"),
            ("test_account_filter", "pageview", True, "test_account_filter"),
        ]
    )
    def test_a_created_cohort_says_why_it_is_not_realtime(
        self, _name: str, criteria: str, filter_test_accounts: bool, reason: str
    ) -> None:
        pageview = {
            "type": "behavioral",
            "key": "$pageview",
            "event_type": "events",
            "value": "performed_event",
            "time_value": 7,
            "time_interval": "day",
        }
        if criteria == "sequence":
            leaf = {
                **pageview,
                "value": "performed_event_sequence",
                "seq_event": "$feature_flag_called",
                "seq_event_type": "events",
                "seq_time_value": 1,
                "seq_time_interval": "day",
            }
            leaves = [leaf]
        elif criteria == "action":
            action = create_action(team=self.team, name="Signed up", steps_json=[{"event": "signed_up"}])
            leaves = [{**pageview, "key": action.id, "event_type": "actions"}]
        elif criteria == "action_with_a_string_id":
            action = create_action(team=self.team, name="Signed up", steps_json=[{"event": "signed_up"}])
            leaves = [{**pageview, "key": str(action.id), "event_type": "actions"}]
        elif criteria == "daily_cohort_reference":
            daily = Cohort.objects.create(
                team=self.team,
                name="Daily",
                cohort_type=None,
                filters={
                    "properties": {"type": "AND", "values": [{**pageview, "value": "performed_event_first_time"}]}
                },
            )
            leaves = [pageview, {"type": "cohort", "key": "id", "value": daily.id}]
        else:
            leaves = [pageview]

        response = self.client.post(
            f"/api/projects/{self.team.id}/cohorts/",
            {
                "name": "New",
                "filters": {
                    "properties": {"type": "OR", "values": [{"type": "AND", "values": leaves}]},
                    "filterTestAccounts": filter_test_accounts,
                },
            },
            format="json",
        )

        assert response.status_code == 201, response.json()
        assert (response.json()["realtime"]["state"], response.json()["realtime"]["reason"]) == ("daily", reason)

    @parameterized.expand(
        [
            ("window_in_days", [_REALTIME_PAGEVIEW_LEAF], "AND", None, 200),
            (
                "counted_since_a_date",
                [{**_REALTIME_PAGEVIEW_LEAF, "value": "performed_event_multiple", "explicit_datetime": "2026-11-01"}],
                "AND",
                "unsupported_time_range",
                400,
            ),
            (
                "counted_in_hours",
                [{**_REALTIME_PAGEVIEW_LEAF, "value": "performed_event_multiple", "explicit_datetime": "-24h"}],
                "AND",
                "unsupported_time_range",
                400,
            ),
            ("negated_only", [_NEGATED_PAGEVIEW_LEAF], "AND", "negated_criteria", 400),
            (
                "or_with_a_negated_alternative",
                [_REALTIME_PAGEVIEW_LEAF, _NEGATED_PAGEVIEW_LEAF],
                "OR",
                "negated_criteria",
                400,
            ),
        ]
    )
    def test_an_off_cohort_names_the_criteria_a_turn_on_refuses(
        self, _name: str, leaves: list[dict], root: str, reason: str | None, turn_on_status: int
    ) -> None:
        cohort = self._cohort(*leaves, root=root)

        realtime = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/").json()["realtime"]
        turned_on = self._switch(cohort, True)

        refusal_code = "realtime_refused" if reason else None
        assert (realtime["state"], realtime["reason"], turned_on.status_code, turned_on.json().get("code")) == (
            "off",
            reason,
            turn_on_status,
            refusal_code,
        )

    @parameterized.expand(
        [
            (
                "counted_since_a_date",
                {"value": "performed_event_multiple", "explicit_datetime": "2026-11-01"},
                "unsupported_time_range",
            ),
            ("negated_only", {"negation": True}, "negated_criteria"),
        ]
    )
    def test_a_cohort_that_is_on_names_the_criteria_nothing_can_prepare(
        self, _name: str, overrides: dict, reason: str
    ) -> None:
        cohort = self._cohort({**_REALTIME_PAGEVIEW_LEAF, **overrides}, enabled=True)

        realtime = self.client.get(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/").json()["realtime"]

        assert (realtime["state"], realtime["reason"]) == ("needs_attention", reason)

    @parameterized.expand(
        [
            ("sent_in_a_patch", False, "patch", {"realtime_enabled": True}, "json", 400, "realtime_enabled_read_only"),
            # DRF reads a boolean left out of form data as false.
            ("left_out_of_a_multipart_put", True, "put", {"name": "Renamed"}, "multipart", 200, None),
        ]
    )
    def test_an_update_cannot_change_the_switch(
        self, _name: str, enabled: bool, method: str, data: dict, data_format: str, status: int, code: str | None
    ) -> None:
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=enabled)

        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/", data, format=data_format
        )

        cohort.refresh_from_db()
        assert (response.status_code, response.json().get("code"), cohort.realtime_enabled) == (status, code, enabled)

    def _restrict(self, cohort: Cohort, access_level: str) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team,
            resource="cohort",
            resource_id=str(cohort.id),
            access_level=access_level,
            organization_member=self.organization_membership,
        )

    def _limit_events(self, report_user_action: MagicMock) -> list[dict]:
        return [
            {key: call.args[2][key] for key in ("limit", "allowed", "used", "source")}
            for call in report_user_action.call_args_list
            if call.args[1] == "cohort realtime limit reached"
        ]

    @parameterized.expand(
        [
            ("included_cohort_not_editable", "realtime_refused", None),
            # A load-test team runs the pipeline, but its users must not turn realtime on.
            ("team_processing", "realtime_unavailable", None),
            # The cohort and the one it includes need a slot each, and the default limit leaves one.
            (
                "one_slot_left_for_two_cohorts",
                "realtime_limit_reached",
                {"limit": "cohorts", "allowed": 3, "used": 2, "source": "switch"},
            ),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_turning_on_is_refused_before_anything_is_written(
        self, name: str, code: str, limit_event: dict | None, report_user_action: MagicMock
    ) -> None:
        included = self._cohort(_REALTIME_PAGEVIEW_LEAF)
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF, {"type": "cohort", "key": "id", "value": included.id})
        if name == "team_processing":
            RealtimeCohortTeamAccess.objects.filter(team=self.team).update(level=RealtimeCohortLevel.PROCESSING)
        elif name == "included_cohort_not_editable":
            self._restrict(included, "viewer")
        else:
            for _ in range(2):
                self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        enabled = Cohort.objects.filter(team=self.team, realtime_enabled_at__isnull=False)
        enabled_before = set(enabled.values_list("id", flat=True))

        response = self._switch(cohort, True)

        assert (response.status_code, response.json()["code"]) == (400, code)
        assert set(enabled.values_list("id", flat=True)) == enabled_before
        assert self._limit_events(report_user_action) == ([limit_event] if limit_event else [])

    @parameterized.expand(
        [
            (
                "never_joined",
                True,
                "This project hasn't joined the real-time cohorts beta. A project member can join from Feature "
                "previews in PostHog, or with a personal API key or OAuth token that has the cohort:write scope.",
            ),
            (
                "join_running",
                True,
                "Real-time cohorts are being set up for this project. Try again in a few minutes.",
            ),
            ("turning_on_while_the_join_is_closed", True, "Real-time cohorts aren't available for this project."),
            (
                "turning_off_in_a_project_that_never_joined",
                False,
                "Real-time cohorts aren't available for this project.",
            ),
        ]
    )
    @override_settings(
        REALTIME_COHORT_TEAM_ALLOWLIST="none",
        BEHAVIORAL_BACKFILL_MERGE_GATE_ATTESTED=True,
        BEHAVIORAL_BACKFILL_DURABILITY_ATTESTED=True,
        BEHAVIORAL_BACKFILL_PERSON_SIZING_ATTESTED=True,
        BEHAVIORAL_BACKFILL_PERSON_TTL_ATTESTED=True,
        BEHAVIORAL_BACKFILL_PERSON_TOPIC_BYTES_BUDGET=1_000_000,
    )
    def test_switching_in_a_project_that_has_not_joined_says_what_to_do(
        self, name: str, enabled: bool, detail: str
    ) -> None:
        self.enterContext(
            override_instance_config("REALTIME_COHORT_JOIN_OPEN", name != "turning_on_while_the_join_is_closed")
        )
        RealtimeCohortTeamAccess.objects.filter(team=self.team).delete()
        if name == "join_running":
            assert self.client.post(f"/api/projects/{self.team.id}/realtime_cohorts/join/").status_code == 200

        response = self._switch(self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=not enabled), enabled)

        assert (response.status_code, response.json()["code"]) == (400, "realtime_unavailable")
        assert response.json()["detail"] == detail

    @parameterized.expand(
        [
            param(
                "window_past_the_plan",
                window_days=15,
                limit_event={"limit": "history_days", "allowed": 14, "used": None, "source": "edit"},
            ),
            # The editor resends unchanged criteria with every save, and a date is not judged again as it ages.
            param("rename_of_a_cohort_whose_start_date_aged_past_the_plan", start_days_ago=60),
            # The editor drops `filterTestAccounts` when it loads a cohort, so its rename sends no key.
            param(
                "rename_from_the_editor_of_a_cohort_whose_start_date_aged_past_the_plan",
                start_days_ago=60,
                stored_filter_test_accounts=False,
            ),
            param(
                "includes_a_cohort_that_is_off_with_no_slot_left",
                others_on=2,
                includes="off",
                limit_event={"limit": "cohorts", "allowed": 3, "used": 3, "source": "edit"},
            ),
            param(
                "includes_a_cohort_that_is_off_past_the_plan",
                includes="off",
                included_days=15,
                limit_event={"limit": "history_days", "allowed": 14, "used": None, "source": "edit"},
            ),
            param("includes_a_cohort_that_is_on_with_no_slot_left", others_on=1, includes="on"),
            # The turn-on after the save refuses a cohort the editor can't edit, and a refusal here would name it.
            param(
                "includes_a_cohort_past_the_plan_that_the_editor_cannot_edit",
                includes="off",
                included_days=15,
                included_access="viewer",
            ),
            param("window_past_the_plan_of_a_cohort_that_is_off", enabled=False, window_days=15),
            # Migration 0023 turned on the cohorts of teams whose users don't see realtime cohorts.
            param("window_past_the_plan_outside_the_realtime_gate", inside_gate=False, window_days=15),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_an_edit_of_a_cohort_that_is_on_has_to_fit_the_plan(
        self,
        _name: str,
        report_user_action: MagicMock,
        *,
        enabled: bool = True,
        inside_gate: bool = True,
        start_days_ago: int | None = None,
        window_days: int = 7,
        others_on: int = 0,
        includes: Literal["off", "on"] | None = None,
        included_days: int = 7,
        included_access: str | None = None,
        limit_event: dict | None = None,
        stored_filter_test_accounts: bool | None = None,
    ) -> None:
        leaf = {
            key: value for key, value in _REALTIME_PAGEVIEW_LEAF.items() if key not in ("bytecode", "conditionHash")
        }
        if start_days_ago is not None:
            leaf["explicit_datetime"] = (timezone.now() - timedelta(days=start_days_ago)).date().isoformat()
        cohort = self._cohort(leaf, enabled=enabled)
        if stored_filter_test_accounts is not None:
            Cohort.objects.filter(pk=cohort.pk).update(
                filters={
                    "properties": {"type": "AND", "values": [leaf]},
                    "filterTestAccounts": stored_filter_test_accounts,
                }
            )
        if not inside_gate:
            RealtimeCohortTeamAccess.objects.filter(team=self.team).update(level=RealtimeCohortLevel.PROCESSING)
        for _ in range(others_on):
            self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        edited = [{**leaf, "time_value": window_days}]
        if includes is not None:
            included = self._cohort({**leaf, "time_value": included_days}, enabled=includes == "on")
            if included_access is not None:
                self._restrict(included, included_access)
            edited.append({"type": "cohort", "key": "id", "value": included.id})

        response = self.client.patch(
            f"/api/projects/{self.team.id}/cohorts/{cohort.id}/",
            {"name": "Renamed", "filters": {"properties": {"type": "AND", "values": edited}}},
            format="json",
        )

        cohort.refresh_from_db()
        assert (response.status_code, response.json().get("code")) == (
            (400, "realtime_limit_reached") if limit_event else (200, None)
        ), response.json()
        assert cohort.name == ("Realtime" if limit_event else "Renamed")
        assert self._limit_events(report_user_action) == ([limit_event] if limit_event else [])

    @parameterized.expand(
        [
            param(
                "test_account_filter",
                edit="test_account_filter",
                expected=(400, "realtime_criteria_unsupported", "test_account_filter"),
                sentence='Realtime cohorts can\'t apply "Filter out internal and test users".',
            ),
            param(
                "action_criterion",
                edit="action",
                expected=(400, "realtime_criteria_unsupported", "action_criteria"),
                sentence="One of the criteria is an action, which realtime cohorts can't match on.",
            ),
            param(
                "time_range_the_backfill_refuses",
                edit="time_range",
                expected=(400, "realtime_criteria_unsupported", "unsupported_time_range"),
                sentence="Use a range of whole days back from today",
            ),
            param(
                "negated_only_criterion_the_backfill_refuses",
                edit="negation",
                expected=(400, "realtime_criteria_unsupported", "negated_criteria"),
                sentence="Put each negated criterion in a group that matches all criteria",
            ),
            param("test_account_filter_outside_the_realtime_gate", edit="test_account_filter", inside_gate=False),
            param("time_range_outside_the_realtime_gate", edit="time_range", inside_gate=False, saved_type="realtime"),
            param(
                "test_account_filter_of_a_cohort_an_active_workflow_relies_on",
                edit="test_account_filter",
                workflow=True,
                expected=(400, "cohort_used_by_workflows", None),
                sentence="stops the cohort updating in real time",
            ),
            param(
                "time_range_of_a_cohort_an_active_workflow_relies_on",
                edit="time_range",
                workflow=True,
                expected=(400, "cohort_used_by_workflows", None),
                sentence="Changing its criteria would send",
            ),
            param(
                "cohort_type_only",
                edit="cohort_type",
                expected=(400, "realtime_criteria_unsupported", None),
                sentence="Undo the change",
            ),
            # A calculation past the member cap types a cohort that is on daily.
            param("rename_of_a_cohort_that_is_on_and_daily", edit="rename", stored="daily"),
            param(
                "rename_of_a_cohort_whose_stored_time_range_the_backfill_refuses",
                edit="rename",
                stored="time_range",
                saved_type="realtime",
            ),
            param(
                "restore_that_changes_the_criteria",
                edit="window",
                stored="deleted",
                deleted=False,
                saved_type="realtime",
            ),
            param(
                "delete_that_changes_the_criteria",
                edit="test_account_filter",
                deleted=True,
                expected=(400, "realtime_criteria_unsupported", "test_account_filter"),
                sentence='Realtime cohorts can\'t apply "Filter out internal and test users".',
            ),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_an_edit_that_takes_a_cohort_that_is_on_out_of_realtime_is_refused(
        self,
        _name: str,
        report_user_action: MagicMock,
        *,
        edit: Literal["test_account_filter", "action", "time_range", "negation", "window", "cohort_type", "rename"],
        expected: tuple[int, str | None, str | None] = (200, None, None),
        sentence: str | None = None,
        inside_gate: bool = True,
        workflow: bool = False,
        stored: Literal["daily", "deleted", "time_range"] | None = None,
        deleted: bool | None = None,
        saved_type: str | None = None,
    ) -> None:
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        if stored == "daily":
            Cohort.objects.filter(pk=cohort.pk).update(cohort_type=None)
        elif stored == "deleted":
            Cohort.objects.filter(pk=cohort.pk).update(deleted=True)
        elif stored == "time_range":
            Cohort.objects.filter(pk=cohort.pk).update(
                filters={"properties": {"type": "AND", "values": [{**_REALTIME_PAGEVIEW_LEAF, **_HOURS_RANGE}]}}
            )
        cohort.refresh_from_db()
        stored_filters = cohort.filters
        if not inside_gate:
            RealtimeCohortTeamAccess.objects.filter(team=self.team).update(level=RealtimeCohortLevel.PROCESSING)
        if workflow:
            create_workflow_for_test(
                team_id=self.team.id,
                name="Workflow",
                status="active",
                actions=[
                    {"id": "trigger_node", "type": "trigger", "config": {"type": "cohort", "cohort_id": cohort.id}}
                ],
            )
        leaf = {
            key: value for key, value in _REALTIME_PAGEVIEW_LEAF.items() if key not in ("bytecode", "conditionHash")
        }
        if edit == "action":
            action = create_action(team=self.team, name="Signed up", steps_json=[{"event": "signed_up"}])
            leaf = {**leaf, "key": action.id, "event_type": "actions"}
        elif edit == "time_range":
            leaf = {**leaf, **_HOURS_RANGE}
        elif edit == "negation":
            leaf = {**leaf, "negation": True}
        elif edit == "window":
            leaf = {**leaf, "time_value": 3}
        body: dict[str, Any] = {
            "filters": {
                "properties": {"type": "AND", "values": [leaf]},
                "filterTestAccounts": edit == "test_account_filter",
            }
        }
        if edit == "rename":
            body = {"name": "Renamed"}
        elif edit == "cohort_type":
            body = {"cohort_type": None}
        if deleted is not None:
            body["deleted"] = deleted

        response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/", body, format="json")

        status_code, code, reason = expected
        assert (response.status_code, response.json().get("code")) == (status_code, code), response.json()
        assert response.json().get("attr") == (
            "filters" if code == "realtime_criteria_unsupported" and edit != "cohort_type" else None
        )
        blocked = [
            call.args[2] for call in report_user_action.call_args_list if call.args[1] == "cohort realtime edit blocked"
        ]
        assert [(event["reason"], event["cohort_type"], event["cohort_id"]) for event in blocked] == (
            [(reason, CohortType.REALTIME if edit in ("time_range", "negation") else None, cohort.id)]
            if code == "realtime_criteria_unsupported"
            else []
        )
        assert all("filters" not in event for event in blocked)
        cohort.refresh_from_db()
        assert cohort.realtime_enabled
        if status_code == 200:
            assert cohort.cohort_type == saved_type
            return
        assert (cohort.filters, cohort.cohort_type) == (stored_filters, CohortType.REALTIME)
        assert sentence is not None and sentence in response.json()["detail"]

    @parameterized.expand(
        [
            param(
                "made_realtime_again",
                state={
                    "cohort_type": None,
                    "filters": {
                        "properties": {
                            "type": "AND",
                            "values": [{**_REALTIME_PAGEVIEW_LEAF, "value": "performed_event_first_time"}],
                        }
                    },
                },
                edit={"filters": {"properties": {"type": "AND", "values": [_REALTIME_PAGEVIEW_LEAF]}}},
                limit_event={"limit": "cohorts", "allowed": 3, "used": 3, "source": "edit"},
            ),
            param(
                "made_dynamic_again",
                state={"is_static": True},
                edit={"is_static": False},
                limit_event={"limit": "cohorts", "allowed": 3, "used": 3, "source": "edit"},
            ),
            param(
                "restored",
                state={"deleted": True},
                edit={"deleted": False},
                limit_event={"limit": "cohorts", "allowed": 3, "used": 3, "source": "edit"},
            ),
            # The check and the save hold the lock turn-ons take, so a slot taken while the restore ran counts.
            param(
                "restored_while_a_turn_on_takes_the_last_slot",
                state={"deleted": True},
                edit={"deleted": False},
                others_on=2,
                turned_on_during_the_edit=True,
                limit_event={"limit": "cohorts", "allowed": 3, "used": 3, "source": "edit"},
            ),
            # An edit saved while the cohort was deleted held no slot, so nothing judged its criteria until now.
            param(
                "restored_with_criteria_past_the_plan",
                state={
                    "deleted": True,
                    "filters": {
                        "properties": {"type": "AND", "values": [{**_REALTIME_PAGEVIEW_LEAF, "time_value": 15}]}
                    },
                },
                edit={"deleted": False},
                others_on=0,
                limit_event={"limit": "history_days", "allowed": 14, "used": None, "source": "edit"},
            ),
        ]
    )
    @patch("posthog.api.cohort.report_user_action")
    def test_an_edit_that_brings_back_a_cohort_that_is_on_is_judged_like_a_turn_on(
        self,
        _name: str,
        report_user_action: MagicMock,
        *,
        state: dict,
        edit: dict,
        limit_event: dict,
        others_on: int = 3,
        turned_on_during_the_edit: bool = False,
    ) -> None:
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        Cohort.objects.filter(id=cohort.id).update(**state)
        if state.get("deleted"):
            AsyncDeletion.objects.create(
                deletion_type=DeletionType.Cohort_full, team_id=self.team.id, key=f"{cohort.pk}_{cohort.version}"
            )
        for _ in range(others_on):
            self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)

        def turn_on_during_the_edit(_cohort: Cohort) -> bool:
            if turned_on_during_the_edit:
                self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
            return False

        with patch("posthog.api.cohort.will_create_loops", side_effect=turn_on_during_the_edit):
            response = self.client.patch(f"/api/projects/{self.team.id}/cohorts/{cohort.id}/", edit, format="json")

        assert (response.status_code, response.json().get("code")) == (400, "realtime_limit_reached"), response.json()
        assert self._limit_events(report_user_action) == [limit_event]
        assert AsyncDeletion.objects.filter(key=f"{cohort.pk}_{cohort.version}").count() == (
            1 if state.get("deleted") else 0
        )

    def test_turning_off_hides_names_of_parents_the_member_cannot_view(self) -> None:
        cohort = self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        reference = {"key": "id", "type": "cohort", "value": cohort.id}
        hidden = self._cohort(reference, enabled=True)
        Cohort.objects.filter(id=hidden.id).update(name="Hidden parent")
        self._restrict(hidden, "none")
        self._cohort(reference, enabled=True)

        response = self._switch(cohort, False)

        assert response.status_code == 400
        assert "2 cohort(s) that include this cohort as criteria: Realtime and 1 more." in response.json()["detail"]
        assert "Hidden parent" not in response.json()["detail"]

    def test_the_project_says_whether_realtime_cohorts_are_served_and_the_slot_limit(self) -> None:
        self._cohort(_REALTIME_PAGEVIEW_LEAF, enabled=True)
        self._cohort(_REALTIME_PAGEVIEW_LEAF)
        served = self.client.get(f"/api/projects/{self.team.id}/").json()["realtime_cohorts"]
        RealtimeCohortTeamAccess.objects.filter(team=self.team).update(level=RealtimeCohortLevel.PROCESSING)
        not_served = self.client.get(f"/api/projects/{self.team.id}/").json()["realtime_cohorts"]

        assert (served, not_served) == (
            {"access": "serving", "cohorts_used": 1, "max_cohorts": 3},
            {"access": "off", "cohorts_used": None, "max_cohorts": None},
        )


class TestCohortPopulationModeValidation(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch("posthog.api.cohort.restricts_any_property", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_context(self, request: Any | None = None, team: Any | None = None) -> dict[str, Any]:
        if request is None:
            request = MagicMock(
                method="PATCH", FILES={}, user=MagicMock(is_authenticated=True, distinct_id="test-user")
            )
        if team is None:
            team = MagicMock(
                id=1,
                uuid="00000000-0000-0000-0000-000000000001",
                organization_id="00000000-0000-0000-0000-000000000002",
            )
        return {"request": request, "team": team, "team_id": 1}

    @parameterized.expand(
        [
            (
                "flag_off",
                Cohort(id=1, is_static=True),
                {"population_mode": "replace", "query": {"kind": "HogQLQuery", "query": "select 1"}},
                None,
                False,
                "The static cohort replace option is not enabled.",
            ),
            (
                "on_create",
                None,
                {
                    "name": "new",
                    "is_static": True,
                    "population_mode": "replace",
                    "query": {"kind": "HogQLQuery", "query": "select 1"},
                },
                MagicMock(method="POST", FILES={}, user=MagicMock(is_authenticated=True, distinct_id="test-user")),
                True,
                "population_mode cannot be specified on create.",
            ),
            (
                "dynamic_cohort",
                Cohort(id=1, is_static=False),
                {"population_mode": "replace", "query": {"kind": "HogQLQuery", "query": "select 1"}},
                None,
                True,
                "population_mode is only supported on static cohorts.",
            ),
            (
                "csv_in_same_request",
                Cohort(id=1, is_static=True),
                {"population_mode": "replace", "query": {"kind": "HogQLQuery", "query": "select 1"}},
                MagicMock(
                    method="PATCH",
                    FILES={"csv": SimpleUploadedFile("test.csv", b"id\n1")},
                    user=MagicMock(is_authenticated=True, distinct_id="test-user"),
                ),
                True,
                "population_mode cannot be used with CSV uploads.",
            ),
            (
                "replace_without_query",
                Cohort(id=1, is_static=True),
                {"population_mode": "replace"},
                None,
                True,
                "population_mode requires query in the same request.",
            ),
            (
                "append_without_query",
                Cohort(id=1, is_static=True),
                {"population_mode": "append"},
                None,
                True,
                "population_mode requires query in the same request.",
            ),
        ]
    )
    def test_population_mode_rejection_matrix(
        self,
        _name: str,
        instance: Cohort | None,
        payload: dict,
        request: Any | None,
        flag_enabled: bool,
        expected_error: str,
    ) -> None:
        context = self._make_context(request=request)
        with patch("posthog.api.cohort.is_static_cohort_replace_enabled", return_value=flag_enabled):
            serializer = CohortSerializer(instance=instance, data=payload, context=context, partial=True)
            assert not serializer.is_valid()
            assert expected_error in serializer.errors["population_mode"]

    def test_population_mode_rejected_when_no_team_in_context(self) -> None:
        cohort = Cohort(id=1, is_static=True)
        context = {"request": MagicMock(method="PATCH", FILES={})}
        serializer = CohortSerializer(
            instance=cohort,
            data={"population_mode": "replace", "query": {"kind": "HogQLQuery", "query": "select 1"}},
            context=context,
            partial=True,
        )
        assert not serializer.is_valid()
        assert "The static cohort replace option is not enabled." in serializer.errors["population_mode"]

    def test_population_mode_invalid_choice_rejected(self) -> None:
        cohort = Cohort(id=1, is_static=True)
        context = self._make_context()
        with patch("posthog.api.cohort.is_static_cohort_replace_enabled", return_value=True):
            serializer = CohortSerializer(
                instance=cohort,
                data={"population_mode": "invalid_mode", "query": {"kind": "HogQLQuery", "query": "select 1"}},
                context=context,
                partial=True,
            )
            assert not serializer.is_valid()
            assert serializer.errors["population_mode"][0].code == "invalid_choice"

    @parameterized.expand([("replace", "replace"), ("append", "append")])
    def test_population_mode_valid_choices(self, _name: str, mode: str) -> None:
        cohort = Cohort(id=1, is_static=True)
        context = self._make_context()
        with patch("posthog.api.cohort.is_static_cohort_replace_enabled", return_value=True):
            serializer = CohortSerializer(
                instance=cohort,
                data={"population_mode": mode, "query": {"kind": "HogQLQuery", "query": "select 1"}},
                context=context,
                partial=True,
            )
            assert serializer.is_valid(), serializer.errors
            assert serializer.validated_data["population_mode"] == mode
