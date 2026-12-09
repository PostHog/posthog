from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils.timezone import now

from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIRequestFactory

from posthog.hogql.database.database import Database

from posthog.constants import AvailableFeature
from posthog.models.activity_logging.activity_log import ActivityLog, Detail, log_activity
from posthog.models.organization import Organization
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.data_catalog.backend.facade.models import Metric
from products.data_modeling.backend.facade.models import DataWarehouseManagedViewSet, DataWarehouseSavedQuery
from products.data_quality.backend.facade import api
from products.data_quality.backend.facade.enums import CheckRunStatus, CheckSeverity, CheckType, SubjectType
from products.data_quality.backend.logic import checks as checks_logic
from products.data_quality.backend.logic.posthog_tables import by_name
from products.data_quality.backend.logic.runner import run_check
from products.data_quality.backend.logic.subject_schedules import SubjectScheduleKey, SubjectSchedules
from products.data_quality.backend.models import DataQualityCheck, DataQualityCheckRun, DataQualitySuiteRun
from products.data_quality.backend.presentation.serializers import DataQualitySuiteRunSerializer
from products.data_quality.backend.presentation.views import DataQualityCheckViewSet
from products.warehouse_sources.backend.models.credential import DataWarehouseCredential
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable

if TYPE_CHECKING:
    from posthog.models.team import Team

from .schedule_helpers import schedule_client

START_SUITE = "products.data_quality.backend.logic.checks.sync_connect"
REPORT_USER_ACTION = "products.data_quality.backend.presentation.views.report_user_action"


class TestMetricCheckAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.metric = Metric.objects.for_team(self.team.id).create(
            team=self.team,
            name="signups",
            definition={"kind": "HogQLQuery", "query": "SELECT 10 AS signups"},
            referenced_table_names=[],
        )
        self.temporal = schedule_client()
        self.connect = AsyncMock(return_value=self.temporal)
        self.enterContext(patch("products.data_quality.backend.logic.schedules.async_connect", self.connect))
        self.url = f"/api/projects/{self.team.id}/data_quality_checks"
        self.suites_url = f"/api/projects/{self.team.id}/data_quality_runs"
        self.subject = {"subject_type": "metric", "subject_uuid": str(self.metric.id)}
        self.subject_query = f"subject_type=metric&subject_uuid={self.metric.id}"

    def _create(self) -> dict:
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"{self.url}/",
                {
                    **self.subject,
                    "check_type": "custom_sql",
                    "config": {"query": "SELECT * FROM {metric} WHERE signups < 100"},
                },
            )
        assert response.status_code == 201, response.content
        return response.json()

    @parameterized.expand(
        [
            ("list", "get", ""),
            ("health", "get", "health/"),
            ("schedule", "get", "schedule/"),
            ("output_schema", "get", "output_schema/"),
        ]
    )
    def test_a_subject_named_by_something_other_than_a_uuid_is_rejected(
        self, _name: str, method: str, suffix: str
    ) -> None:
        response = getattr(self.client, method)(
            f"{self.url}/{suffix}?subject_type=metric&subject_uuid={self.metric.name}"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "subject_uuid" in response.json()["attr"]

    def test_checks_do_not_expose_access_control_actions(self) -> None:
        check = self._create()
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team,
            trigger="manual",
            subject_type=SubjectType.METRIC,
            subject_uuid=self.metric.id,
        )
        for parent, identifier in ((self.url, check["id"]), (self.suites_url, suite.id)):
            for action in (
                "access_controls",
                "resource_access_controls",
                "global_access_controls",
                "users_with_access",
            ):
                response = self.client.get(f"{parent}/{identifier}/{action}/")
                assert response.status_code == 404, response.content

    def test_schedule_change_refuses_queries_the_editor_cannot_run(self) -> None:
        check = self._create()
        denied = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="restricted_orders",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
        )
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check["id"]).update(
            config={"query": "SELECT * FROM {metric} WHERE EXISTS (SELECT 1 FROM restricted_orders)"},
        )
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(denied.id),
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()
        with patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda name, *a, **k: name == "hogql-warehouse-access-control",
        ):
            response = self.client.patch(f"{self.url}/schedule/", {**self.subject, "interval": "6hour"})
        assert response.status_code == 403, response.content
        schedule = api.get_schedule(self.team.id, "metric", self.metric.id)
        assert schedule is not None
        assert schedule.interval == "24hour"

    def test_metric_check_authoring_schedule_and_overview(self) -> None:
        assert self.client.get(f"{self.url}/schedule/?{self.subject_query}").status_code == 404
        assert self.client.patch(f"{self.url}/schedule/", {**self.subject, "enabled": False}).status_code == 404
        check = self._create()
        assert [
            entry["check_type"] for entry in self.client.get(f"{self.url}/check_types/?subject_type=metric").json()
        ] == ["custom_sql"]
        assert self.client.get(f"{self.url}/?{self.subject_query}").json()["results"][0]["id"] == check["id"]
        schedule = self.client.get(f"{self.url}/schedule/?{self.subject_query}").json()
        assert schedule["interval"] == "24hour"
        patched = self.client.patch(f"{self.url}/schedule/", {**self.subject, "interval": "6hour", "enabled": False})
        assert patched.status_code == 200
        assert patched.json()["interval"] == "6hour"
        assert patched.json()["enabled"] is False
        edited = self.client.patch(
            f"{self.url}/{check['id']}/", {"config": {"query": "SELECT * FROM {metric} WHERE signups < 50"}}
        )
        assert edited.status_code == 200
        assert edited.json()["fingerprint"] != check["fingerprint"]
        self.metric.name = "registrations"
        self.metric.save(update_fields=["name"])
        row = self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/").json()["results"][0]
        assert row["subject_metric_name"] == "registrations"
        assert "definition" not in row and "values" not in row
        assert self.client.delete(f"{self.url}/{check['id']}/").status_code == 204
        assert self.client.get(f"{self.url}/schedule/?{self.subject_query}").status_code == 200

    def test_the_schedule_listing_covers_every_scheduled_subject_in_one_round_trip(self) -> None:
        events = by_name("events")
        assert events is not None
        self._create()
        with self.captureOnCommitCallbacks(execute=True):
            events_check = self.client.post(
                f"{self.url}/",
                {
                    "subject_type": SubjectType.POSTHOG_TABLE,
                    "subject_uuid": str(events.id),
                    "check_type": CheckType.NOT_NULL,
                    "column_name": "distinct_id",
                    "config": {},
                },
            )
        assert events_check.status_code == status.HTTP_201_CREATED, events_check.json()
        self.connect.reset_mock()

        response = self.client.get(f"{self.url}/schedules/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert sorted((row["subject_type"], row["subject_uuid"]) for row in response.json()) == [
            ("metric", str(self.metric.id)),
            ("posthog_table", str(events.id)),
        ]
        assert {row["interval"] for row in response.json()} == {"24hour"}
        assert self.connect.await_count == 1

    def test_schedule_patch_reuses_one_connection_and_records_snapshots(self) -> None:
        self._create()
        self.connect.reset_mock()

        response = self.client.patch(f"{self.url}/schedule/", {**self.subject, "interval": "6hour", "enabled": False})

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["interval"] == "6hour"
        assert response.json()["enabled"] is False
        assert self.connect.await_count == 1
        entry = ActivityLog.objects.get(
            team_id=self.team.id,
            scope="DataQualityCheckSchedule",
            activity="updated",
        )
        assert entry.detail is not None
        assert entry.detail["changes"] == [
            {
                "type": "DataQualityCheckSchedule",
                "field": "interval",
                "action": "changed",
                "before": "24hour",
                "after": "6hour",
            },
            {
                "type": "DataQualityCheckSchedule",
                "field": "enabled",
                "action": "changed",
                "before": True,
                "after": False,
            },
        ]

    @parameterized.expand([("connection",), ("initial_read",), ("update",), ("read_after",)])
    def test_schedule_service_failure_is_retryable(self, phase: str) -> None:
        self._create()
        if phase == "connection":
            failure = patch(
                "products.data_quality.backend.logic.schedules.async_connect", AsyncMock(side_effect=TimeoutError)
            )
        elif phase == "initial_read":
            failure = patch.object(SubjectSchedules, "describe", AsyncMock(side_effect=TimeoutError))
        elif phase == "update":
            failure = patch.object(SubjectSchedules, "update", AsyncMock(side_effect=TimeoutError))
        else:
            original_describe = SubjectSchedules.describe
            calls = 0

            async def missing_after_update(schedules: SubjectSchedules, key: SubjectScheduleKey) -> object:
                nonlocal calls
                calls += 1
                if calls == 1:
                    return await original_describe(schedules, key)
                return None

            failure = patch.object(SubjectSchedules, "describe", cast(AsyncMock, missing_after_update))
        with failure:
            response = self.client.patch(f"{self.url}/schedule/", {**self.subject, "enabled": False})
        assert response.status_code == 503
        assert self.client.get(f"{self.url}/schedule/?{self.subject_query}").json()["enabled"] is (
            phase != "read_after"
        )

    def test_schedule_history_excludes_manual_suites(self) -> None:
        self._create()
        scheduled = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="scheduled", subject_type=SubjectType.METRIC, subject_uuid=self.metric.id
        )
        DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.METRIC, subject_uuid=self.metric.id
        )
        schedule = self.client.patch(f"{self.url}/schedule/", {**self.subject, "interval": "6hour"}).json()
        assert schedule["last_suite_run"] == str(scheduled.id)

    def test_schedule_history_hides_a_suite_with_revoked_reference_access(self) -> None:
        check = self._create()
        view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="restricted_orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="scheduled", subject_type=SubjectType.METRIC, subject_uuid=self.metric.id
        )
        DataQualityCheckRun.objects.for_team(self.team.id).create(
            team=self.team,
            suite_run=suite,
            quality_check_id=check["id"],
            subject_type=SubjectType.METRIC,
            subject_uuid=self.metric.id,
            check_type=CheckType.CUSTOM_SQL,
            status=CheckRunStatus.PASSED,
            referenced_subjects=[{"subject_type": "view", "subject_uuid": str(view.id)}],
        )
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        assert self.client.get(f"{self.url}/schedule/?{self.subject_query}").json()["last_suite_run"] == str(suite.id)
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(view.id),
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()
        schedule = self.client.patch(f"{self.url}/schedule/", {**self.subject, "interval": "6hour"}).json()
        assert schedule["last_suite_run"] is None
        assert schedule["last_run_at"] is None

    def test_a_metric_that_leaves_hogql_still_takes_presentation_edits(self) -> None:
        check = self._create()
        self.metric.definition = {"kind": "MarkdownDefinition", "content": "Signups per day"}
        self.metric.save(update_fields=["definition"])

        paused = self.client.patch(f"{self.url}/{check['id']}/", {"enabled": False, "description": "paused"})

        assert paused.status_code == status.HTTP_200_OK, paused.content
        assert paused.json()["enabled"] is False
        assert paused.json()["description"] == "paused"
        # The assertion itself still cannot be rewritten against a definition that is no longer there.
        rewritten = self.client.patch(
            f"{self.url}/{check['id']}/", {"config": {"query": "SELECT * FROM {metric} WHERE signups < 10"}}
        )
        assert rewritten.status_code == status.HTTP_400_BAD_REQUEST, rewritten.content
        assert rewritten.json()["detail"] == "Metric checks require a live HogQL definition."

    def test_overview_subject_picker_lists_only_live_hogql_metrics(self) -> None:
        Metric.objects.for_team(self.team.id).create(
            team=self.team,
            name="metric_without_definition",
            definition=None,
            referenced_table_names=[],
        )
        deleted = Metric.objects.for_team(self.team.id).create(
            team=self.team,
            name="deleted_metric",
            definition={"kind": "HogQLQuery", "query": "SELECT 1 AS value"},
            referenced_table_names=[],
        )
        deleted.deleted = True
        deleted.save(update_fields=["deleted"])

        response = self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/metric_subjects/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == [
            {
                "id": str(self.metric.id),
                "name": "signups",
                "display_name": "",
            }
        ]

    def test_metric_manual_run_and_nested_history(self) -> None:
        check = self._create()
        with patch(START_SUITE, return_value=MagicMock(start_workflow=AsyncMock())):
            response = self.client.post(f"{self.url}/{check['id']}/run/")
        assert response.status_code == 200, response.content
        suite = response.json()
        assert suite["subject_uuid"] == str(self.metric.id)
        assert self.client.get(f"{self.suites_url}/{suite['id']}/").status_code == 200
        assert self.client.get(f"{self.suites_url}/{suite['id']}/check_runs/").json() == []
        assert self.client.get(f"{self.url}/{check['id']}/runs/").json() == []

    def test_catalog_denial_hides_metric_checks_across_surfaces(self) -> None:
        self._create()
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(
            team=self.team,
            resource="data_catalog",
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()
        assert self.client.get(f"{self.url}/?{self.subject_query}").status_code == 403
        assert self.client.get(f"{self.url}/schedule/?{self.subject_query}").status_code == 403
        assert self.client.get(f"{self.suites_url}/?{self.subject_query}").status_code == 403
        assert self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/").json()["results"] == []
        assert self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/metric_subjects/").status_code == 403

    @parameterized.expand([("check_assertion", False), ("metric_definition", True)])
    def test_saved_expandable_sources_are_hidden_and_cannot_be_edited_or_run(
        self, _name: str, in_metric_definition: bool
    ) -> None:
        created = self._create()
        source = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS total"}
        )
        expandable_source = "<HogQLQuery query='SELECT * FROM orders' />"
        if in_metric_definition:
            self.metric.definition = {"kind": "HogQLQuery", "query": f"SELECT * FROM {expandable_source}"}
            self.metric.save(update_fields=["definition"])
        else:
            DataQualityCheck.objects.for_team(self.team.id).filter(id=created["id"]).update(
                config={"query": f"SELECT * FROM {{metric}} JOIN {expandable_source} ON 1 = 1"}
            )
        check = DataQualityCheck.objects.for_team(self.team.id).get(id=created["id"])
        original_config = check.config
        original_fingerprint = check.fingerprint
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(source.id),
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()

        for url in (f"{self.url}/?{self.subject_query}", f"{self.url}/"):
            listed = self.client.get(url)
            assert listed.status_code == status.HTTP_200_OK, listed.content
            assert listed.json()["results"] == []
            assert listed.json()["count"] == 0

        assert self.client.get(f"{self.url}/{check.id}/").status_code == status.HTTP_403_FORBIDDEN
        edited = self.client.patch(f"{self.url}/{check.id}/", {"enabled": False})
        assert edited.status_code == status.HTTP_403_FORBIDDEN, edited.content
        with patch(START_SUITE, return_value=MagicMock(start_workflow=AsyncMock())):
            nested_run = self.client.post(f"{self.url}/{check.id}/run/")
            project_run = self.client.post(
                f"/api/projects/{self.team.id}/data_quality_runs/", {"check_ids": [str(check.id)]}
            )
        assert nested_run.status_code == status.HTTP_403_FORBIDDEN, nested_run.content
        assert project_run.status_code == status.HTTP_403_FORBIDDEN, project_run.content
        assert not DataQualitySuiteRun.objects.for_team(self.team.id).exists()
        check.refresh_from_db()
        assert check.config == original_config
        assert check.fingerprint == original_fingerprint
        assert check.enabled

    def test_nested_cte_cannot_expose_history_after_metric_source_changes(self) -> None:
        source = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS total"}
        )
        self.metric.definition = {
            "kind": "HogQLQuery",
            "query": "SELECT * FROM orders UNION ALL "
            "SELECT * FROM (WITH orders AS (SELECT 123 AS total) SELECT * FROM orders)",
        }
        self.metric.referenced_table_names = ["orders"]
        self.metric.save(update_fields=["definition", "referenced_table_names"])
        response = self.client.post(
            f"{self.url}/",
            {
                **self.subject,
                "check_type": "custom_sql",
                "config": {"query": "SELECT * FROM {metric}"},
            },
        )
        assert response.status_code == 201, response.content
        check = DataQualityCheck.objects.for_team(self.team.id).get(id=response.json()["id"])
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team,
            trigger="manual",
            created_by=self.user,
            subject_type=SubjectType.METRIC,
            subject_uuid=self.metric.id,
        )
        with patch(
            "products.data_quality.backend.logic.runner.execute_hogql_query",
            return_value=SimpleNamespace(columns=["failure_count", "observed_value"], results=[[2, 2]]),
        ):
            assert run_check(check, suite, self.team).status == CheckRunStatus.FAILED
        self.metric.definition = {"kind": "HogQLQuery", "query": "SELECT 1 AS total"}
        self.metric.referenced_table_names = []
        self.metric.save(update_fields=["definition", "referenced_table_names"])
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(source.id),
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()

        with patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda name, *args, **kwargs: name == "hogql-warehouse-access-control",
        ):
            for url in (f"{self.url}/{check.id}/runs/", f"{self.suites_url}/{suite.id}/check_runs/"):
                history = self.client.get(url)
                assert history.status_code == 200, history.content
                assert history.json() == []

    @parameterized.expand(
        [
            ("run", "POST", False),
            ("runs", "GET", False),
            ("run_all", "POST", False),
            ("run", "POST", True),
            ("runs", "GET", True),
            ("run_all", "POST", True),
        ]
    )
    def test_restricted_member_can_run_and_read_metric_checks(self, action: str, method: str, denied: bool) -> None:
        check = self._create()
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        if denied:
            source = DataWarehouseSavedQuery.objects.create(
                team=self.team, name="restricted_source", query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
            )
            DataQualityCheck.objects.for_team(self.team.id).filter(id=check["id"]).update(
                config={"query": "SELECT * FROM {metric} JOIN restricted_source ON 1 = 1"}
            )
            AccessControl.objects.create(
                team=self.team,
                resource="warehouse_view",
                resource_id=str(source.id),
                organization_member=self.organization_membership,
                access_level="none",
            )
            warehouse_ac = patch(
                "posthog.hogql.database.database.feature_enabled_or_false",
                side_effect=lambda name, *a, **k: name == "hogql-warehouse-access-control",
            )
            warehouse_ac.start()
            self.addCleanup(warehouse_ac.stop)
        cache.clear()
        with patch(START_SUITE, return_value=MagicMock(start_workflow=AsyncMock())):
            if action == "run_all":
                response = self.client.post(f"{self.suites_url}/", self.subject)
            else:
                response = getattr(self.client, method.lower())(f"{self.url}/{check['id']}/{action}/")
        assert response.status_code == (403 if denied else 200), response.content


class TestCheckViewSetScopes(SimpleTestCase):
    @parameterized.expand(
        [
            ("read", "list", "GET", ["query:read"]),
            ("write", "create", "POST", ["query:read"]),
            ("metric_catalog", "metric_subjects", "GET", ["data_catalog:read", "query:read"]),
        ]
    )
    def test_required_scopes_per_action(self, _name: str, action: str, method: str, expected: list[str]) -> None:
        view = DataQualityCheckViewSet()
        view.action = action

        assert view.dangerously_get_required_scopes(APIRequestFactory().generic(method, "/"), view) == expected


class TestMetricOutputSchemaAPI(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.metric = Metric.objects.for_team(self.team.id).create(
            team=self.team,
            name="daily_signups",
            definition={
                "kind": "HogQLQuery",
                "query": "SELECT toDate('2026-09-08') AS day, count() AS signups FROM events",
            },
            referenced_table_names=["events"],
        )

    def test_returns_the_saved_metrics_output_columns_and_types(self) -> None:
        response = self.client.get(
            f"/api/projects/{self.team.id}/data_quality_checks/output_schema/"
            f"?subject_type=metric&subject_uuid={self.metric.id}"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {
            "columns": [
                {"name": "day", "type": "Nullable(Date)"},
                {"name": "signups", "type": "UInt64"},
            ]
        }


class TestDataQualityCheckAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="orders", query={"kind": "HogQLQuery", "query": "SELECT 1 AS customer_id"}
        )
        self.url = f"/api/projects/{self.team.id}/data_quality_checks"
        self.suites_url = f"/api/projects/{self.team.id}/data_quality_runs"
        self.subject = {"subject_type": SubjectType.VIEW, "subject_uuid": str(self.view.id)}

    def test_non_uuid_check_id_returns_404(self) -> None:
        response = self.client.get(f"{self.url}/999999999/runs/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_model_history_includes_deleted_checks_without_other_models(self) -> None:
        check = self._create_check()
        other_view = DataWarehouseSavedQuery.objects.create(
            team=self.team, name="other_orders", query={"kind": "HogQLQuery", "query": "SELECT 1"}
        )
        other_check = self._create_check(subject_uuid=str(other_view.id))
        for item_id, scope in [
            (self.view.id, "DataWarehouseSavedQuery"),
            (check.id, "DataQualityCheck"),
            (other_check.id, "DataQualityCheck"),
        ]:
            log_activity(
                organization_id=self.organization.id,
                was_impersonated=False,
                team_id=self.team.id,
                user=self.user,
                item_id=str(item_id),
                scope=scope,
                activity="created",
                detail=Detail(name="Example"),
            )
        deleted = self.client.delete(f"{self.url}/{check.id}/")
        assert deleted.status_code == 204
        response = self.client.get(
            f"/api/projects/{self.team.id}/activity_log/",
            {
                "scopes": "DataWarehouseSavedQuery,DataQualityCheck",
                "item_id": str(self.view.id),
            },
        )
        assert response.status_code == 200, response.content
        item_ids = {entry["item_id"] for entry in response.json()["results"]}
        assert str(self.view.id) in item_ids
        assert str(check.id) in item_ids
        assert str(other_check.id) not in item_ids

        response = self.client.get(
            f"/api/projects/{self.team.id}/activity_log/",
            {"scopes": "DataWarehouseSavedQuery,DataQualityCheck", "item_id": str(check.id)},
        )
        assert response.status_code == 200, response.content
        assert {entry["item_id"] for entry in response.json()["results"]} == {str(check.id)}

    def test_deleting_a_check_is_logged_as_a_deletion_not_an_update(self) -> None:
        check = self._create_check()
        assert self.client.delete(f"{self.url}/{check.id}/").status_code == 204

        entry = (
            ActivityLog.objects.filter(team_id=self.team.id, scope="DataQualityCheck", item_id=str(check.id))
            .order_by("-created_at")
            .first()
        )
        assert entry is not None
        assert entry.activity == "deleted"

    @parameterized.expand(
        [
            (
                "create",
                lambda self, check: self.client.post(f"{self.url}/", self._payload(check_type=CheckType.UNIQUE)),
                "data quality check created",
                {"check_type": "unique", "subject_type": "view", "severity": "error", "created_source": "user"},
            ),
            (
                "update",
                lambda self, check: self.client.patch(
                    f"{self.url}/{check.id}/", {"description": "why", "severity": CheckSeverity.ERROR}
                ),
                "data quality check updated",
                {"check_type": "not_null", "subject_type": "view", "changed_fields": ["description"]},
            ),
            (
                "delete",
                lambda self, check: self.client.delete(f"{self.url}/{check.id}/"),
                "data quality check deleted",
                {"check_type": "not_null", "subject_type": "view"},
            ),
            (
                "run_one_check",
                lambda self, check: self.client.post(f"{self.url}/{check.id}/run/"),
                "data quality checks run",
                {"scope": "check", "check_count": 1},
            ),
            (
                "run_subject",
                lambda self, check: self.client.post(f"{self.suites_url}/", self.subject),
                "data quality checks run",
                {"scope": "subject"},
            ),
            (
                "run_project",
                lambda self, check: self.client.post(f"{self.suites_url}/", {}),
                "data quality checks run",
                {"scope": "project", "check_count": 1},
            ),
        ]
    )
    def test_check_actions_are_reported(self, _name, act, event, expected_properties) -> None:
        check = self._create_check()
        with (
            patch(REPORT_USER_ACTION) as report,
            patch(START_SUITE, return_value=MagicMock(start_workflow=AsyncMock())),
        ):
            response = act(self, check)

        assert response.status_code < 300, response.content
        report.assert_called_once()
        assert report.call_args.args[1] == event
        properties = report.call_args.args[2]
        assert {key: properties.get(key) for key in expected_properties} == expected_properties

    def test_check_events_belong_to_the_projects_organization(self) -> None:
        Organization.objects.bootstrap(self.user)
        with patch("posthog.event_usage.posthoganalytics.capture") as capture:
            self._create_check()

        assert capture.call_args.kwargs["groups"]["organization"] == str(self.organization.id)

    def test_recreating_an_existing_check_reports_nothing(self) -> None:
        self._create_check()
        with patch(REPORT_USER_ACTION) as report:
            response = self.client.post(f"{self.url}/", self._payload())

        assert response.status_code == status.HTTP_200_OK
        report.assert_not_called()

    def _subject_query(self, subject_uuid, subject_type: str = SubjectType.VIEW) -> str:
        return f"subject_type={subject_type}&subject_uuid={subject_uuid}"

    def _subject_of(self, subject_uuid, subject_type: str = SubjectType.VIEW) -> dict:
        return {"subject_type": subject_type, "subject_uuid": str(subject_uuid)}

    def _checks_of(self, subject_uuid, subject_type: str = SubjectType.VIEW) -> str:
        return f"{self.url}/?{self._subject_query(subject_uuid, subject_type)}"

    def _runs_of(self, subject_uuid, subject_type: str = SubjectType.VIEW) -> str:
        return f"{self.suites_url}/?{self._subject_query(subject_uuid, subject_type)}"

    def _gate_url(self) -> str:
        return f"/api/projects/{self.team.id}/data_warehouse/data_quality_gate/"

    def _table_subject(self) -> dict:
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="_key", access_secret="_secret")
        table = DataWarehouseTable.objects.create(
            name="orders_source",
            team=self.team,
            columns={"customer_id": "String"},
            credential=credential,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="http://localhost:19000/bucket/orders_source",
        )
        return self._subject_of(table.id, SubjectType.TABLE)

    def _payload(self, **overrides) -> dict:
        return {
            **self.subject,
            "check_type": CheckType.NOT_NULL,
            "column_name": "customer_id",
            **overrides,
        }

    def _create_check(self, **overrides) -> DataQualityCheck:
        response = self.client.post(f"{self.url}/", self._payload(**overrides))
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return DataQualityCheck.objects.for_team(self.team.id).get(id=response.json()["id"])

    def _make_view(self, name: str) -> DataWarehouseSavedQuery:
        return DataWarehouseSavedQuery.objects.create(
            team=self.team, name=name, query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"}
        )

    def _pinned(self, *views: DataWarehouseSavedQuery) -> list[dict[str, str]]:
        return [{"subject_type": str(SubjectType.VIEW), "subject_uuid": str(view.id)} for view in views]

    @parameterized.expand([("view",), ("table",)])
    def test_create_returns_the_fingerprint_and_re_creating_upserts(self, kind: str) -> None:
        subject = self.subject if kind == "view" else self._table_subject()
        created = self.client.post(f"{self.url}/", self._payload(**subject))
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        assert created.json()["fingerprint"]

        again = self.client.post(f"{self.url}/", self._payload(**subject, description="clarified"))

        assert again.status_code == status.HTTP_200_OK
        assert again.json()["id"] == created.json()["id"]
        assert again.json()["description"] == "clarified"
        assert DataQualityCheck.objects.for_team(self.team.id).count() == 1

    @parameterized.expand(
        [
            ("unknown_check_type", {"check_type": "anomaly"}),
            ("config_key_not_in_schema", {"config": {"tolerance": 3}}),
            ("column_required_but_missing", {"column_name": ""}),
            (
                "accepted_values_needs_values",
                {"check_type": CheckType.ACCEPTED_VALUES, "config": {"values": []}},
            ),
        ]
    )
    def test_invalid_definitions_are_rejected(self, _name, overrides: dict) -> None:
        response = self.client.post(f"{self.url}/", self._payload(**overrides))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert DataQualityCheck.objects.for_team(self.team.id).count() == 0

    def test_creating_under_an_unknown_parent_is_rejected(self) -> None:
        response = self.client.post(f"{self.url}/", self._payload(subject_uuid=str(uuid4())))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert DataQualityCheck.objects.for_team(self.team.id).count() == 0

    def test_a_name_cannot_be_reused_within_a_project(self) -> None:
        self._create_check(name="orders_customer_id_not_null")

        clash = self.client.post(
            f"{self.url}/",
            self._payload(column_name="total", name="orders_customer_id_not_null"),
        )

        assert clash.status_code == status.HTTP_409_CONFLICT

    def test_a_differently_typed_config_upserts_instead_of_duplicating(self) -> None:
        # The fingerprint hashes config after its type model parses it, so an agent that sends
        # max_age_minutes as a string matches the check it already created with an int.
        first = self.client.post(
            f"{self.url}/",
            self._payload(check_type=CheckType.FRESHNESS, column_name="created_at", config={"max_age_minutes": 60}),
        )
        assert first.status_code == status.HTTP_201_CREATED

        again = self.client.post(
            f"{self.url}/",
            self._payload(check_type=CheckType.FRESHNESS, column_name="created_at", config={"max_age_minutes": "60"}),
        )

        assert again.status_code == status.HTTP_200_OK
        assert again.json()["id"] == first.json()["id"]
        assert DataQualityCheck.objects.for_team(self.team.id).count() == 1

    def test_re_creating_a_named_check_upserts_rather_than_conflicting(self) -> None:
        # The name belongs to the same check, so an identical re-propose must upsert, not 409.
        created = self.client.post(f"{self.url}/", self._payload(name="orders_customer_id_not_null"))
        assert created.status_code == status.HTTP_201_CREATED

        again = self.client.post(f"{self.url}/", self._payload(name="orders_customer_id_not_null"))

        assert again.status_code == status.HTTP_200_OK
        assert again.json()["id"] == created.json()["id"]

    @parameterized.expand(
        [
            ("view", "type", {"check_type": CheckType.UNIQUE}),
            ("view", "column", {"column_name": "total"}),
            (
                "view",
                "config",
                {"check_type": CheckType.ACCEPTED_VALUES, "config": {"values": ["paid", "refunded"]}},
            ),
            (
                "view",
                "custom_sql",
                {"check_type": CheckType.CUSTOM_SQL, "column_name": "", "config": {"query": "SELECT 1"}},
            ),
            ("table", "type", {"check_type": CheckType.UNIQUE}),
            ("table", "config", {"check_type": CheckType.ROW_COUNT, "column_name": "", "config": {"min": 1}}),
        ]
    )
    def test_editing_the_assertion_keeps_the_check_identity(self, kind: str, _case: str, edit: dict) -> None:
        subject = self.subject if kind == "view" else self._table_subject()
        check = self._create_check(**subject)
        ran_at = now()
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(
            last_status=CheckRunStatus.FAILED, last_run_at=ran_at
        )

        response = self.client.patch(f"{self.url}/{check.id}/", edit)

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["id"] == str(check.id)
        assert body["last_status"] == CheckRunStatus.FAILED
        assert body["last_run_at"] is not None
        assert body["fingerprint"] != check.fingerprint
        check.refresh_from_db()
        assert check.check_type == edit.get("check_type", check.check_type)
        assert check.column_name == edit.get("column_name", check.column_name)
        assert edit.get("config", {}).items() <= check.config.items()
        assert check.created_by == self.user
        assert check.last_run_at == ran_at

    def test_a_metadata_edit_leaves_the_definition_and_its_author_alone(self) -> None:
        check = self._create_check()
        self.client.force_login(self._create_user("metadata-editor@example.com"))

        response = self.client.patch(
            f"{self.url}/{check.id}/", {"name": "renamed", "description": "why this matters", "tags": ["core"]}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        check.refresh_from_db()
        assert check.description == "why this matters"
        assert check.fingerprint == response.json()["fingerprint"]
        assert check.definition_author == self.user

    def test_editing_the_assertion_records_who_authorized_it(self) -> None:
        # Automated runs of a check that reads beyond its subject execute as this user, so it has to
        # be whoever last changed what the check reads, not whoever created it.
        check = self._create_check()
        editor = self._create_user("assertion-editor@example.com")
        self.client.force_login(editor)

        self.client.patch(f"{self.url}/{check.id}/", {"check_type": CheckType.UNIQUE})

        check.refresh_from_db()
        assert check.definition_author == editor

    @parameterized.expand(
        [
            ("re_create_with_no_author", "re_create", "remove", False),
            ("re_create_with_a_deactivated_author", "re_create", "deactivate", False),
            ("rename_with_a_deactivated_author", "rename", "deactivate", False),
            ("put_rename_with_a_deactivated_author", "put_rename", "deactivate", False),
            ("check_type_only_patch_with_a_deactivated_author", "check_type_patch", "deactivate", False),
            ("unchanged_full_put_with_a_deactivated_author", "full_put", "deactivate", False),
            ("unchanged_full_put_with_an_author_who_can_still_run_it", "full_put", "keep", False),
            ("definition_change_with_a_deactivated_author", "definition_change", "deactivate", True),
        ]
    )
    def test_only_a_definition_change_moves_the_author(
        self, _name: str, save: str, author_change: str, moves: bool
    ) -> None:
        check = self._create_check()
        if author_change == "remove":
            DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(definition_author=None)
        elif author_change == "deactivate":
            User.objects.filter(id=self.user.id).update(is_active=False)
        original_author = DataQualityCheck.objects.for_team(self.team.id).get(id=check.id).definition_author
        requester = self._create_user("saving-member@example.com")
        self.client.force_login(requester)

        if save == "re_create":
            response = self.client.post(f"{self.url}/", self._payload())
        elif save == "put_rename":
            response = self.client.put(f"{self.url}/{check.id}/", {"check_type": check.check_type, "name": "renamed"})
        elif save == "full_put":
            response = self.client.put(
                f"{self.url}/{check.id}/",
                {"check_type": check.check_type, "column_name": check.column_name, "config": check.config},
            )
        elif save == "check_type_patch":
            response = self.client.patch(f"{self.url}/{check.id}/", {"check_type": check.check_type})
        elif save == "definition_change":
            response = self.client.patch(f"{self.url}/{check.id}/", {"check_type": CheckType.UNIQUE})
        else:
            response = self.client.patch(f"{self.url}/{check.id}/", {"name": "renamed"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        check.refresh_from_db()
        assert check.definition_author == (requester if moves else original_author)

    @parameterized.expand([("unchanged_full_put", "full_put"), ("check_type_patch_with_a_rename", "check_type_patch")])
    def test_an_unchanged_definition_keeps_its_author_after_its_column_type_becomes_known(
        self, _name: str, save: str
    ) -> None:
        with patch.object(checks_logic, "subject_column_type", return_value=None):
            check = self._create_check(check_type=CheckType.ACCEPTED_VALUES, config={"values": ["200", "404"]})
        stored = self.client.get(f"{self.url}/{check.id}/").json()
        self.client.force_login(self._create_user("saving-member@example.com"))

        with patch.object(checks_logic, "subject_column_type", return_value="Int64"):
            if save == "full_put":
                response = self.client.put(
                    f"{self.url}/{check.id}/",
                    {key: stored[key] for key in ("check_type", "column_name", "config")},
                )
            else:
                response = self.client.patch(
                    f"{self.url}/{check.id}/", {"check_type": stored["check_type"], "name": "renamed"}
                )

        assert response.status_code == status.HTTP_200_OK, response.json()
        check.refresh_from_db()
        assert (check.definition_author, check.config, check.fingerprint) == (
            self.user,
            stored["config"],
            stored["fingerprint"],
        )

    @parameterized.expand(
        [
            ("re_pointed", "re_point"),
            ("hard_deleted", "hard_delete"),
        ]
    )
    def test_a_re_create_whose_check_changes_before_the_lock_writes_nothing(self, _name: str, change: str) -> None:
        check = self._create_check(severity=CheckSeverity.ERROR)
        editor = self._create_user("concurrent-editor@example.com")
        self.client.force_login(self._create_user("re-creator@example.com"))
        find = checks_logic._find_by_fingerprint
        re_pointed = False

        def re_point_the_check_after_the_lookup(
            team_id: int, subject_type: str, subject_uuid: str, fingerprint: str
        ) -> DataQualityCheck | None:
            nonlocal re_pointed
            found = find(team_id, subject_type, subject_uuid, fingerprint)
            if not re_pointed:
                row = DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id)
                if change == "hard_delete":
                    row.delete()
                else:
                    row.update(column_name="total", fingerprint=uuid4().hex, definition_author=editor)
                re_pointed = True
            return found

        with patch.object(checks_logic, "_find_by_fingerprint", side_effect=re_point_the_check_after_the_lookup):
            response = self.client.post(
                f"{self.url}/",
                self._payload(description="re-proposed", severity=CheckSeverity.WARN, enabled=False),
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "concurrent_edit"
        if change == "hard_delete":
            assert not DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).exists()
            return
        check.refresh_from_db()
        assert (check.column_name, check.definition_author, check.description, check.severity, check.enabled) == (
            "total",
            editor,
            "",
            CheckSeverity.ERROR,
            True,
        )

    def test_editing_into_another_active_definition_writes_nothing(self) -> None:
        taken = self._create_check(check_type=CheckType.UNIQUE, name="orders_customer_id_unique")
        check = self._create_check(column_name="total")

        response = self.client.patch(
            f"{self.url}/{check.id}/",
            {"check_type": CheckType.UNIQUE, "column_name": "customer_id", "description": "not saved either"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "duplicate_definition"
        check.refresh_from_db()
        assert check.column_name == "total"
        assert check.description == ""
        assert taken.fingerprint != check.fingerprint

    def test_editing_onto_a_taken_name_is_a_field_error(self) -> None:
        self._create_check(check_type=CheckType.UNIQUE, name="orders_customer_id_unique")
        check = self._create_check(column_name="total")

        response = self.client.patch(f"{self.url}/{check.id}/", {"name": "orders_customer_id_unique"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "name"
        check.refresh_from_db()
        assert check.name == ""

    @parameterized.expand([("transient_contention", 1, True), ("sustained_contention", 5, False)])
    def test_an_edit_retries_a_definition_that_keeps_moving_only_so_often(
        self, _name: str, moves: int, saved: bool
    ) -> None:
        check = self._create_check(column_name="total")
        build_candidate = checks_logic._candidate_definition
        remaining = moves

        def move_the_definition(
            team: "Team", current: DataQualityCheck, requested: dict[str, object]
        ) -> checks_logic._CandidateDefinition:
            nonlocal remaining
            if remaining:
                remaining -= 1
                DataQualityCheck.objects.for_team(team.id).filter(id=current.id).update(fingerprint=uuid4().hex)
            return build_candidate(team, current, requested)

        with patch.object(checks_logic, "_candidate_definition", side_effect=move_the_definition) as candidate:
            response = self.client.patch(f"{self.url}/{check.id}/", {"description": "why this matters"})

        check.refresh_from_db()
        if saved:
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert check.description == "why this matters"
            return
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "concurrent_edit"
        assert response.json()["attr"] is None
        assert response.json()["detail"]
        assert candidate.call_count == checks_logic._MAX_EDIT_ATTEMPTS
        assert check.description == ""

    def test_an_edit_the_compiler_could_never_run_is_a_config_field_error(self) -> None:
        check = self._create_check()

        response = self.client.patch(
            f"{self.url}/{check.id}/",
            {"check_type": CheckType.CUSTOM_SQL, "column_name": "", "config": {"query": "SELECT ("}},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "config"
        check.refresh_from_db()
        assert check.check_type == CheckType.NOT_NULL
        assert check.column_name == "customer_id"

    def test_a_definition_freed_by_deletion_becomes_a_new_check(self) -> None:
        # The old check keeps its own id and history; reusing the definition must not resurrect it.
        first = self._create_check()
        assert self.client.delete(f"{self.url}/{first.id}/").status_code == status.HTTP_204_NO_CONTENT

        again = self.client.post(f"{self.url}/", self._payload())

        assert again.status_code == status.HTTP_201_CREATED, again.json()
        assert again.json()["id"] != str(first.id)
        first.refresh_from_db()
        assert first.deleted is True

    def test_a_name_freed_by_deletion_can_be_used_again(self) -> None:
        # A deleted check keeps its name as history. Holding it against a new check would make the
        # delete irreversible for anyone who wants that name back.
        first = self._create_check(name="orders_customer_id_not_null")
        assert self.client.delete(f"{self.url}/{first.id}/").status_code == status.HTTP_204_NO_CONTENT

        again = self.client.post(f"{self.url}/", self._payload(column_name="total", name="orders_customer_id_not_null"))

        assert again.status_code == status.HTTP_201_CREATED, again.json()
        assert again.json()["id"] != str(first.id)

    def test_a_definition_race_lost_to_the_constraint_reads_as_a_conflict(self) -> None:
        # Two rows can both clear the duplicate precheck and race to commit one fingerprint; the
        # active-only constraint settles it, and the loser must see the same field error the
        # precheck raises rather than a 500.
        winner = self._create_check(check_type=CheckType.UNIQUE)
        loser = self._create_check(column_name="total")

        with patch.object(checks_logic, "_ensure_definition_available", return_value=None):
            response = self.client.patch(
                f"{self.url}/{loser.id}/", {"check_type": CheckType.UNIQUE, "column_name": "customer_id"}
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "duplicate_definition"
        loser.refresh_from_db()
        assert loser.column_name == "total"
        assert winner.check_type == CheckType.UNIQUE

    def test_a_name_race_lost_to_the_constraint_reads_as_a_conflict(self) -> None:
        # Two rows can both clear the name precheck and race to commit one name; the constraint
        # settles it, and the loser must see the same field error the precheck raises, not a 500.
        self._create_check(check_type=CheckType.UNIQUE, name="orders_customer_id_unique")
        loser = self._create_check(column_name="total")

        with patch.object(checks_logic, "_name_taken", side_effect=[False, True]):
            response = self.client.patch(f"{self.url}/{loser.id}/", {"name": "orders_customer_id_unique"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "name"
        loser.refresh_from_db()
        assert loser.name == ""

    def test_a_racing_identical_create_returns_the_winning_row_not_a_500(self) -> None:
        # Two identical creates can both miss the fingerprint lookup and race to insert; the uniqueness
        # constraint lets only one win. Simulate the loser by making its lookup miss the row the winner
        # already committed: it must catch the IntegrityError, refetch, and return the winner with 200.
        winner = self._create_check()

        with patch.object(checks_logic, "_find_by_fingerprint", side_effect=[None, winner]):
            response = self.client.post(f"{self.url}/", self._payload(description="racing"))

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["id"] == str(winner.id)
        assert DataQualityCheck.objects.for_team(self.team.id).count() == 1

    @parameterized.expand([("unscoped", "", None), ("single_view", SubjectType.VIEW, "view")])
    def test_suite_run_subject_type_is_null_when_not_scoped_to_one_subject(self, _name, stored, expected) -> None:
        # A manual check-id or multi-subject run stores a blank subject_type, but the response schema
        # only permits table/view -- surface the unscoped case as null, never a blank string.
        suite_run = DataQualitySuiteRun(team=self.team, trigger="manual", subject_type=stored)

        assert DataQualitySuiteRunSerializer(suite_run).data["subject_type"] == expected

    @parameterized.expand([("not_a_list", {"label": 1}), ("non_string_element", [{"nested": 1}])])
    def test_tags_must_be_a_list_of_strings(self, _name, tags) -> None:
        # The model field is untyped JSON; the serializer pins it to a list of strings so the generated
        # client and Zod schema are typed rather than accepting arbitrary JSON.
        response = self.client.post(f"{self.url}/", self._payload(tags=tags))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert DataQualityCheck.objects.for_team(self.team.id).count() == 0

    def test_a_workflow_that_cannot_start_does_not_strand_a_running_suite(self) -> None:
        check = self._create_check()

        with patch(START_SUITE, side_effect=RuntimeError("temporal down")):
            response = self.client.post(f"{self.url}/{check.id}/run/")

        assert response.status_code >= 500
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).latest("created_at")
        assert suite_run.status == "failed"
        assert suite_run.finished_at is not None

    def test_soft_delete_hides_the_check_but_keeps_it_readable_by_id(self) -> None:
        check = self._create_check()

        assert self.client.delete(f"{self.url}/{check.id}/").status_code == status.HTTP_204_NO_CONTENT

        assert self.client.get(f"{self.url}/").json()["results"] == []
        check.refresh_from_db()
        assert check.deleted is True
        assert check.enabled is False

    def test_list_narrows_by_subject_and_by_check_type(self) -> None:
        self._create_check()
        self._create_check(check_type=CheckType.UNIQUE)
        other_view = self._make_view("refunds")
        other = self.client.post(f"{self.url}/", self._payload(subject_uuid=str(other_view.id)))
        assert other.status_code == status.HTTP_201_CREATED

        everything = self.client.get(f"{self.url}/")
        scoped = self.client.get(self._checks_of(self.view.id))
        filtered = self.client.get(f"{self._checks_of(self.view.id)}&check_type={CheckType.UNIQUE}")

        assert len(everything.json()["results"]) == 3
        assert {row["subject_uuid"] for row in scoped.json()["results"]} == {str(self.view.id)}
        assert len(scoped.json()["results"]) == 2
        assert [row["check_type"] for row in filtered.json()["results"]] == [CheckType.UNIQUE]

    def test_unnamed_checks_on_one_subject_come_back_newest_first(self) -> None:
        # A name is optional, so most checks on a subject sort on the same blank value. Without a
        # tiebreak the page a caller receives is whatever order the database happened to return.
        oldest = self._create_check(column_name="a")
        middle = self._create_check(column_name="b")
        newest = self._create_check(column_name="c")

        listed = self.client.get(self._checks_of(self.view.id))

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert [row["id"] for row in listed.json()["results"]] == [str(newest.id), str(middle.id), str(oldest.id)]

    def test_check_types_exposes_a_config_schema_per_type(self) -> None:
        response = self.client.get(f"{self.url}/check_types/?subject_type={SubjectType.VIEW}")

        assert response.status_code == status.HTTP_200_OK
        by_type = {row["check_type"]: row for row in response.json()}
        assert set(by_type) == {
            "not_null",
            "unique",
            "accepted_values",
            "relationships",
            "row_count",
            "freshness",
            "custom_sql",
        }
        assert by_type["accepted_values"]["config_schema"]["required"] == ["values"]
        assert by_type["row_count"]["requires_column"] is False

    @parameterized.expand(
        [
            ("no_checks", [], "unknown"),
            ("all_passing", [(CheckSeverity.ERROR, CheckRunStatus.PASSED)], "healthy"),
            (
                "error_severity_failure",
                [(CheckSeverity.ERROR, CheckRunStatus.FAILED), (CheckSeverity.WARN, CheckRunStatus.PASSED)],
                "failing",
            ),
            (
                "warn_only_failure",
                [(CheckSeverity.WARN, CheckRunStatus.FAILED), (CheckSeverity.ERROR, CheckRunStatus.PASSED)],
                "warn",
            ),
            (
                "execution_error_outranks_a_warning",
                [(CheckSeverity.WARN, CheckRunStatus.FAILED), (CheckSeverity.ERROR, CheckRunStatus.ERRORED)],
                "erroring",
            ),
        ]
    )
    def test_health_rolls_up_the_worst_outcome(self, _name, states: list[tuple], expected: str) -> None:
        for index, (severity, last_status) in enumerate(states):
            DataQualityCheck.objects.for_team(self.team.id).create(
                team=self.team,
                subject_type=SubjectType.VIEW,
                saved_query_id=self.view.id,
                subject_name="orders",
                check_type=CheckType.NOT_NULL,
                column_name=f"col_{index}",
                fingerprint=uuid4().hex,
                severity=severity,
                last_status=last_status,
            )

        response = self.client.get(f"{self.url}/health/?{self._subject_query(self.view.id)}")

        assert response.status_code == status.HTTP_200_OK
        rollups = response.json()
        assert [entry["health"] for entry in rollups] == ([expected] if states else [])
        assert sum(entry["checks_total"] for entry in rollups) == len(states)
        failing = self.client.get(f"{self.url}/failing_count/")
        assert failing.json() == {"count": sum(1 for _, last_status in states if last_status == CheckRunStatus.FAILED)}

    def test_health_ignores_disabled_checks(self) -> None:
        # A disabled failing check must not drive the verdict, or health would read 'failing' while
        # checks_failing counts 0 -- the verdict and the counts have to agree.
        common = {
            "team": self.team,
            "subject_type": SubjectType.VIEW,
            "saved_query_id": self.view.id,
            "subject_name": "orders",
            "check_type": CheckType.NOT_NULL,
            "severity": CheckSeverity.ERROR,
        }
        DataQualityCheck.objects.for_team(self.team.id).create(
            column_name="enabled_col", fingerprint=uuid4().hex, last_status=CheckRunStatus.PASSED, **common
        )
        DataQualityCheck.objects.for_team(self.team.id).create(
            column_name="disabled_col",
            fingerprint=uuid4().hex,
            last_status=CheckRunStatus.FAILED,
            enabled=False,
            **common,
        )

        response = self.client.get(f"{self.url}/health/?{self._subject_query(self.view.id)}")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == [
            {
                "subject_type": SubjectType.VIEW,
                "subject_uuid": str(self.view.id),
                "health": "healthy",
                "checks_total": 1,
                "checks_failing": 0,
            }
        ]

    def test_run_returns_a_pollable_suite_run(self) -> None:
        check = self._create_check()

        with patch(START_SUITE, return_value=MagicMock(start_workflow=AsyncMock())):
            response = self.client.post(f"{self.url}/{check.id}/run/")

        assert response.status_code == status.HTTP_200_OK
        suite_run = DataQualitySuiteRun.objects.for_team(self.team.id).get(id=response.json()["id"])
        assert suite_run.status == "running"
        assert response.json()["workflow_id"] == suite_run.workflow_id
        # The handle is only pollable if it carries the subject: the nested routes filter on it.
        polled = self.client.get(f"{self.suites_url}/{suite_run.id}/")
        assert polled.status_code == status.HTTP_200_OK
        listed = self.client.get(self._runs_of(self.view.id))
        assert str(suite_run.id) in {row["id"] for row in listed.json()["results"]}

    def test_running_a_whole_subject_records_it_on_the_report(self) -> None:
        self._create_check()

        with patch(START_SUITE, return_value=MagicMock(start_workflow=AsyncMock())):
            response = self.client.post(f"{self.suites_url}/", self.subject)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["subject_uuid"] == str(self.view.id)

    def test_a_subject_filter_leaves_out_the_sweeps_that_span_several(self) -> None:
        mine = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=self.view.id
        )
        sweep = DataQualitySuiteRun.objects.for_team(self.team.id).create(team=self.team, trigger="manual")
        DataQualityCheckRun.objects.for_team(self.team.id).create(
            team=self.team,
            suite_run=mine,
            subject_type=SubjectType.VIEW,
            subject_uuid=self.view.id,
            subject_name="orders",
            check_type=CheckType.NOT_NULL,
            check_fingerprint=uuid4().hex,
            status=CheckRunStatus.FAILED,
            failed_row_count=3,
        )

        listed = self.client.get(self._runs_of(self.view.id))

        assert {row["id"] for row in listed.json()["results"]} == {str(mine.id)}
        unfiltered = self.client.get(f"{self.suites_url}/")
        assert {row["id"] for row in unfiltered.json()["results"]} == {str(mine.id), str(sweep.id)}
        check_runs = self.client.get(f"{self.suites_url}/{mine.id}/check_runs/")
        assert [row["subject_name"] for row in check_runs.json()] == ["orders"]

    def test_check_runs_name_the_check_each_row_ran(self) -> None:
        named = self._create_check(name="orders_customer_id_not_null")
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=self.view.id
        )
        for quality_check in (named, None):
            DataQualityCheckRun.objects.for_team(self.team.id).create(
                team=self.team,
                suite_run=suite,
                quality_check=quality_check,
                subject_type=SubjectType.VIEW,
                subject_uuid=self.view.id,
                subject_name="orders",
                check_type=CheckType.NOT_NULL,
                check_fingerprint=uuid4().hex,
                status=CheckRunStatus.PASSED,
            )

        response = self.client.get(f"{self.suites_url}/{suite.id}/check_runs/")

        assert response.status_code == status.HTTP_200_OK
        assert {row["check_name"] for row in response.json()} == {"orders_customer_id_not_null", None}

    def test_listing_a_subjects_checks_leaves_out_the_ones_reading_a_denied_subject(self) -> None:
        # The parent gate cleared "customers", but a check under it names the denied "orders" in its
        # config, which the routes that address one check already refuse to serve.
        allowed = self._make_view("customers")
        DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            subject_type=SubjectType.VIEW,
            saved_query_id=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            config={"query": "SELECT 1 FROM orders"},
            fingerprint=uuid4().hex,
        )
        self._deny_the_view()

        listed = self.client.get(self._checks_of(allowed.id))

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert listed.json()["results"] == []

    def test_a_subjects_health_leaves_out_the_checks_reading_a_denied_subject(self) -> None:
        # The rollup counts the same checks the list serves, so one the list withholds must not be
        # counted back in here: checks_failing answers the same question one step removed.
        allowed = self._make_view("customers")
        DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            subject_type=SubjectType.VIEW,
            saved_query_id=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            config={"query": "SELECT 1 FROM orders"},
            fingerprint=uuid4().hex,
            last_status=CheckRunStatus.FAILED,
        )
        self._deny_the_view()

        health = self.client.get(f"{self.url}/health/?{self._subject_query(allowed.id)}")

        assert health.status_code == status.HTTP_200_OK, health.json()
        assert health.json() == []
        assert self.client.get(f"{self.url}/failing_count/").json() == {"count": 0}

    @parameterized.expand([("pinned", True), ("recorded before pinning", False)])
    def test_editing_a_check_does_not_unlock_the_history_it_used_to_read(self, _name: str, pinned: bool) -> None:
        # Authorizing history against the definition the check carries *now* lets a member point a
        # check that reads the denied "orders" at something harmless and then read what it recorded:
        # the compiled query, the failed-row count and the observed value. A run that pinned no
        # references is judged by its type rather than by the edited check.
        allowed = self._make_view("customers")
        reads_orders = {"query": "SELECT 1 FROM orders"}
        check = DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            subject_type=SubjectType.VIEW,
            saved_query_id=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            config=reads_orders,
            fingerprint=uuid4().hex,
        )
        api.record_check_run(
            self.team.id,
            suite_run=DataQualitySuiteRun.objects.for_team(self.team.id).create(team=self.team, trigger="manual"),
            quality_check=check,
            subject_type=SubjectType.VIEW,
            subject_uuid=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            check_config=reads_orders,
            referenced_subjects=self._pinned(self.view) if pinned else None,
            check_fingerprint=check.fingerprint,
            status=CheckRunStatus.FAILED,
            failed_row_count=3,
            compiled_query="SELECT * FROM orders",
        )
        ran_at = now()
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(
            last_status=CheckRunStatus.FAILED,
            last_run_at=ran_at,
            last_succeeded_at=ran_at,
            failing_since=ran_at,
        )
        url = f"{self.url}/{check.id}"
        authorized_edit = self.client.patch(url + "/", {"config": {"query": "SELECT 1 FROM customers"}})
        assert authorized_edit.status_code == status.HTTP_200_OK, authorized_edit.json()
        self._deny_the_view()

        edited = self.client.patch(url + "/", {"check_type": CheckType.NOT_NULL, "column_name": "id", "config": {}})
        history = self.client.get(f"{url}/runs/")

        assert edited.status_code == status.HTTP_200_OK, edited.json()
        assert edited.json()["last_status"] is None
        assert edited.json()["last_run_at"] is None
        assert edited.json()["last_succeeded_at"] is None
        assert edited.json()["failing_since"] is None
        assert history.status_code == status.HTTP_200_OK
        assert history.json() == []
        check.refresh_from_db()
        assert check.last_status == CheckRunStatus.FAILED
        assert check.last_run_at == ran_at
        assert check.last_succeeded_at == ran_at
        assert check.failing_since == ran_at

    def test_re_creating_a_check_does_not_unlock_the_history_it_used_to_read(self) -> None:
        # A create lands on the existing row when the definition fingerprints the same, so posting a
        # harmless definition is a second way to ask for a check whose last run read the denied
        # "orders" -- one that list hides, retrieve 403s, runs/ empties and patch redacts.
        allowed = self._make_view("customers")
        safe = {"check_type": CheckType.NOT_NULL, "column_name": "id", "config": {}}
        created = self.client.post(f"{self.url}/", {**self._subject_of(allowed.id), **safe})
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        check = DataQualityCheck.objects.for_team(self.team.id).get(id=created.json()["id"])
        api.record_check_run(
            self.team.id,
            suite_run=DataQualitySuiteRun.objects.for_team(self.team.id).create(team=self.team, trigger="manual"),
            quality_check=check,
            subject_type=SubjectType.VIEW,
            subject_uuid=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            check_config={"query": "SELECT 1 FROM orders"},
            referenced_subjects=self._pinned(self.view),
            check_fingerprint=check.fingerprint,
            status=CheckRunStatus.FAILED,
            failed_row_count=3,
            compiled_query="SELECT * FROM orders",
        )
        ran_at = now()
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(
            last_status=CheckRunStatus.FAILED,
            last_run_at=ran_at,
            last_succeeded_at=ran_at,
            failing_since=ran_at,
        )
        self._deny_the_view()

        recreated = self.client.post(f"{self.url}/", {**self._subject_of(allowed.id), **safe})

        assert recreated.status_code == status.HTTP_200_OK, recreated.json()
        assert recreated.json()["last_status"] is None
        assert recreated.json()["last_run_at"] is None
        assert recreated.json()["last_succeeded_at"] is None
        assert recreated.json()["failing_since"] is None
        check.refresh_from_db()
        assert check.last_status == CheckRunStatus.FAILED
        assert check.failing_since == ran_at

    def test_accepted_values_are_stored_as_the_column_holds_them(self) -> None:
        # The editor can only send strings. Whether the coercion is wired into the create path at all
        # is what this covers; the type matrix itself is unit-tested against the spec.
        view = self._make_view("payments")
        DataWarehouseSavedQuery.objects.filter(id=view.id).update(columns={"amount": "Nullable(Int64)"})

        response = self.client.post(
            f"{self.url}/",
            self._payload(
                subject_uuid=str(view.id),
                check_type=CheckType.ACCEPTED_VALUES,
                column_name="amount",
                config={"values": ["1", "2"]},
            ),
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        check = DataQualityCheck.objects.for_team(self.team.id).get(id=response.json()["id"])
        assert check.config["values"] == [1.0, 2.0]

    def _deny_the_view(self) -> None:
        # Deny the default member object-level access to the "orders" view, the way the HogQL
        # database sees it -- so denied_subject_names() picks it up and the endpoint hides it.
        self._deny_object("warehouse_view", str(self.view.id))

    def _deny_object(self, resource: str, resource_id: str, access_level: str = "none") -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            organization_member=self.organization_membership,
            access_level=access_level,
        )
        # Warehouse table/view denial only flows into the HogQL database behind this flag.
        warehouse_ac = patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda name, *a, **k: name == "hogql-warehouse-access-control",
        )
        warehouse_ac.start()
        self.addCleanup(warehouse_ac.stop)
        cache.clear()

    def test_the_catalog_lists_a_subject_the_member_may_only_read_as_not_editable(self) -> None:
        self._deny_object("warehouse_view", str(self.view.id), access_level="viewer")

        response = self.client.get(f"{self.url}/subjects/")

        assert response.status_code == status.HTTP_200_OK, response.content
        editable_by_name = {row["name"]: row["editable"] for row in response.json()}
        assert editable_by_name["orders"] is False

    def test_the_catalog_marks_nothing_editable_for_a_read_only_token(self) -> None:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="read only",
            secure_value=hash_key_value(token),
            scopes=["query:read", "warehouse_objects:read"],
        )
        self.client.logout()

        response = self.client.get(f"{self.url}/subjects/", HTTP_AUTHORIZATION=f"Bearer {token}")

        assert response.status_code == status.HTTP_200_OK, response.content
        editable_by_name = {row["name"]: row["editable"] for row in response.json()}
        assert "orders" in editable_by_name
        assert not any(editable_by_name.values())

    def test_the_catalog_narrows_by_search_and_subject_type(self) -> None:
        DataWarehouseSavedQuery.objects.create(team=self.team, name="Orders_daily", query={"kind": "HogQLQuery"})
        DataWarehouseSavedQuery.objects.create(team=self.team, name="refunds", query={"kind": "HogQLQuery"})

        by_search = self.client.get(f"{self.url}/subjects/", {"search": "ORDERS", "subject_type": "view"})
        assert by_search.status_code == status.HTTP_200_OK, by_search.content
        assert [row["name"] for row in by_search.json()] == ["Orders_daily", "orders"]

        events = self.client.get(f"{self.url}/subjects/", {"search": "events", "subject_type": "posthog_table"})
        assert [(row["name"], bool(row["columns"])) for row in events.json()] == [("events", True)]

        bare = self.client.get(f"{self.url}/subjects/", {"search": "events", "include_columns": "false"})
        assert [(row["name"], row["columns"]) for row in bare.json()] == [("events", {})]

    def test_the_catalog_pages_with_limit_and_offset(self) -> None:
        DataWarehouseSavedQuery.objects.create(team=self.team, name="refunds", query={"kind": "HogQLQuery"})
        everything = [row["id"] for row in self.client.get(f"{self.url}/subjects/").json()]

        first = self.client.get(f"{self.url}/subjects/", {"limit": 2}).json()
        second = self.client.get(f"{self.url}/subjects/", {"limit": 2, "offset": 2}).json()

        assert [row["id"] for row in first + second] == everything[:4]
        assert len(everything) > 4
        assert self.client.get(f"{self.url}/subjects/", {"limit": 0}).status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("list", lambda self, check, suite: self.client.get(self._checks_of(self.view.id))),
            ("retrieve", lambda self, check, suite: self.client.get(f"{self.url}/{check.id}/")),
            ("create", lambda self, check, suite: self.client.post(f"{self.url}/", self._payload())),
            (
                "partial_update",
                lambda self, check, suite: self.client.patch(f"{self.url}/{check.id}/", {"description": "edited"}),
            ),
            ("run", lambda self, check, suite: self.client.post(f"{self.url}/{check.id}/run/")),
            ("runs", lambda self, check, suite: self.client.get(f"{self.url}/{check.id}/runs/")),
            ("run_subject", lambda self, check, suite: self.client.post(f"{self.suites_url}/", self.subject)),
            (
                "health",
                lambda self, check, suite: self.client.get(f"{self.url}/health/?{self._subject_query(self.view.id)}"),
            ),
            ("suite_runs_list", lambda self, check, suite: self.client.get(self._runs_of(self.view.id))),
            ("suite_run_retrieve", lambda self, check, suite: self.client.get(f"{self.suites_url}/{suite.id}/")),
        ]
    )
    def test_a_denied_subject_blocks_every_action(self, _name: str, call) -> None:
        check = self._create_check()
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=self.view.id
        )
        self._deny_the_view()

        response = call(self, check, suite)
        assert response.status_code in (
            status.HTTP_403_FORBIDDEN,
            status.HTTP_404_NOT_FOUND,
        ), response.status_code

    def test_deleting_a_denied_subject_does_not_hand_its_history_over(self) -> None:
        # An orphan resolves to an empty name, which matches no denial, so deleting the view would
        # otherwise lift the member's denial along with it.
        self._create_check()
        self._deny_the_view()
        view_id = self.view.id
        self.view.delete()

        assert self.client.get(self._checks_of(view_id)).status_code == status.HTTP_403_FORBIDDEN

    def test_an_unrestricted_member_still_reads_an_orphaned_subjects_checks(self) -> None:
        # Orphaned history stays reachable: checks on a deleted subject are skipped, not hidden.
        self._create_check()
        view_id = self.view.id
        self.view.delete()

        assert self.client.get(self._checks_of(view_id)).status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("custom_sql", CheckType.CUSTOM_SQL, "", {"query": "SELECT 1 FROM orders"}),
            ("relationships", CheckType.RELATIONSHIPS, "customer_id", None),
        ]
    )
    def test_a_denied_referenced_subject_blocks_authoring(self, _name, check_type, column_name, config) -> None:
        # The parent is not the only subject a check reads: custom_sql selects arbitrary tables
        # and relationships names a second subject. Authoring one that reads the denied "orders" from an
        # allowed subject must 403 -- the worker runs it with team scope only, a count oracle otherwise.
        allowed = self._make_view("customers")
        if config is None:
            config = {"to_subject_type": SubjectType.VIEW, "to_subject_uuid": str(self.view.id), "to_column": "id"}
        self._deny_the_view()

        response = self.client.post(
            f"{self.url}/",
            self._payload(subject_uuid=str(allowed.id), check_type=check_type, column_name=column_name, config=config),
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert DataQualityCheck.objects.for_team(self.team.id).count() == 0

    def test_a_denied_source_table_stays_denied_under_the_key_a_query_writes(self) -> None:
        allowed = self._make_view("customers")
        charges = DataWarehouseTable.objects.create(
            team=self.team,
            name="stripe_charges",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://bucket/stripe_charges",
            external_data_source=ExternalDataSource.objects.create(team=self.team, source_type="Stripe"),
        )
        reads_charges = self._payload(
            check_type=CheckType.CUSTOM_SQL, column_name="", config={"query": "SELECT 1 FROM stripe.charges"}
        )
        created = self.client.post(f"{self.url}/", {**self._subject_of(allowed.id), **reads_charges})
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        self._deny_object("warehouse_table", str(charges.id))

        with patch.object(Database, "create_for", side_effect=Database.create_for) as build:
            listed = self.client.get(self._checks_of(allowed.id))
            recreated = self.client.post(f"{self.url}/", {**self._subject_of(allowed.id), **reads_charges})

        build.assert_not_called()
        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert listed.json()["results"] == []
        assert recreated.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand(
        [
            ("a_definition_that_names_a_table_outside_the_warehouse", "SELECT {index} FROM events", 1),
            ("a_definition_that_names_a_readable_view", "SELECT {index} FROM customers", 0),
            ("no_names_at_all", "SELECT {index}", 0),
        ]
    )
    def test_a_listing_builds_the_callers_warehouse_database_at_most_once(
        self, _name: str, query: str, expected_builds: int
    ) -> None:
        allowed = self._make_view("customers")
        for index in range(3):
            self._create_check(
                subject_uuid=str(allowed.id),
                check_type=CheckType.CUSTOM_SQL,
                column_name="",
                config={"query": query.format(index=index)},
            )
        self._deny_the_view()

        with patch.object(Database, "create_for", side_effect=Database.create_for) as build:
            listed = self.client.get(self._checks_of(allowed.id))

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert len(listed.json()["results"]) == 3
        assert build.call_count == expected_builds

    def test_the_backing_table_of_a_deleted_view_is_denied_like_any_other(self) -> None:
        allowed = self._make_view("customers")
        orphaned = self._make_view("daily_orders")
        backing_table = DataWarehouseTable.objects.create(
            team=self.team,
            name=orphaned.name,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern=f"s3://bucket/{orphaned.folder_path}/{orphaned.normalized_name}",
        )
        DataWarehouseSavedQuery.objects.filter(id=orphaned.id).update(
            table=backing_table, is_materialized=True, deleted=True
        )
        reads_backing_table = self._payload(
            check_type=CheckType.CUSTOM_SQL, column_name="", config={"query": f"SELECT 1 FROM {backing_table.name}"}
        )
        created = self.client.post(f"{self.url}/", {**self._subject_of(allowed.id), **reads_backing_table})
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        self._deny_object("warehouse_table", str(backing_table.id))

        listed = self.client.get(self._checks_of(allowed.id))
        recreated = self.client.post(f"{self.url}/", {**self._subject_of(allowed.id), **reads_backing_table})

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert listed.json()["results"] == []
        assert recreated.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand(
        [
            ("raw_trino", {"executionTarget": "managed_trino", "sendRawQuery": True}, False),
            ("direct_connection", {"connectionId": "018f0000-0000-0000-0000-000000000001"}, False),
            ("managed_viewset", {}, True),
        ]
    )
    def test_a_readable_view_that_hogql_cannot_reference_blocks_authoring(
        self, _name: str, engine_keys: dict[str, Any], in_managed_viewset: bool
    ) -> None:
        allowed = self._make_view("customers")
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="unreferenceable",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id", **engine_keys},
            managed_viewset=(
                DataWarehouseManagedViewSet.objects.create(team=self.team, kind="revenue_analytics")
                if in_managed_viewset
                else None
            ),
        )
        self._deny_the_view()

        response = self.client.post(
            f"{self.url}/",
            self._payload(
                subject_uuid=str(allowed.id),
                check_type=CheckType.CUSTOM_SQL,
                column_name="",
                config={"query": "SELECT 1 FROM unreferenceable"},
            ),
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert DataQualityCheck.objects.for_team(self.team.id).count() == 0

    def test_a_database_build_that_fails_refuses_rather_than_500s(self) -> None:
        allowed = self._make_view("customers")
        self._create_check(
            subject_uuid=str(allowed.id),
            check_type=CheckType.CUSTOM_SQL,
            column_name="",
            config={"query": "SELECT 1 FROM events"},
        )
        self._deny_the_view()

        with patch.object(Database, "create_for", side_effect=RuntimeError("a saved query will not parse")):
            response = self.client.get(self._checks_of(allowed.id))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "Could not verify your access to this table or view."

    @parameterized.expand([("patch",), ("put",)])
    def test_editing_a_check_to_read_a_denied_subject_writes_nothing(self, method: str) -> None:
        # The stored definition cleared the denial; the candidate one has to clear it too, or an edit
        # is the way to point a visible check at a table the member cannot read.
        allowed = self._make_view("customers")
        check = self._create_check(subject_uuid=str(allowed.id), column_name="id")
        self._deny_the_view()

        response = getattr(self.client, method)(
            f"{self.url}/{check.id}/",
            {"check_type": CheckType.CUSTOM_SQL, "column_name": "", "config": {"query": "SELECT 1 FROM orders"}},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        check.refresh_from_db()
        assert check.check_type == CheckType.NOT_NULL

    @parameterized.expand([("patch",), ("put",), ("presentation",)])
    def test_editing_a_check_with_an_unreadable_stored_definition_writes_nothing(self, method: str) -> None:
        allowed = self._make_view("customers")
        check = self._create_check(
            subject_uuid=str(allowed.id),
            check_type=CheckType.CUSTOM_SQL,
            column_name="",
            config={"query": "SELECT 1 FROM orders"},
        )
        original_fingerprint = check.fingerprint
        self._deny_the_view()
        changes = (
            {"enabled": False}
            if method == "presentation"
            else {"check_type": CheckType.CUSTOM_SQL, "column_name": "", "config": {"query": "SELECT 1"}}
        )

        response = getattr(self.client, "patch" if method == "presentation" else method)(
            f"{self.url}/{check.id}/", changes
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        check.refresh_from_db()
        assert check.config == {"query": "SELECT 1 FROM orders"}
        assert check.fingerprint == original_fingerprint
        assert check.enabled

    def test_editing_rechecks_access_when_the_stored_definition_changes_before_locking(self) -> None:
        allowed = self._make_view("customers")
        check = self._create_check(
            subject_uuid=str(allowed.id),
            check_type=CheckType.CUSTOM_SQL,
            column_name="",
            config={"query": "SELECT 1 FROM customers"},
        )
        author = self._create_user("definition-author@example.com")
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(definition_author=author)
        concurrent_config = {"query": "SELECT 1 FROM orders"}
        concurrent_fingerprint = api.compute_fingerprint(
            subject_type=check.subject_type,
            subject_uuid=str(check.subject_uuid),
            check_type=check.check_type,
            column_name=check.column_name,
            config=concurrent_config,
        )
        self._deny_the_view()
        build_candidate = checks_logic._candidate_definition
        definition_changed = False

        def replace_definition_before_lock(
            team: "Team", current: DataQualityCheck, requested: dict[str, object]
        ) -> checks_logic._CandidateDefinition:
            nonlocal definition_changed
            if not definition_changed:
                DataQualityCheck.objects.for_team(team.id).filter(id=current.id).update(
                    config=concurrent_config, fingerprint=concurrent_fingerprint
                )
                definition_changed = True
            return build_candidate(team, current, requested)

        with patch.object(checks_logic, "_candidate_definition", side_effect=replace_definition_before_lock):
            response = self.client.patch(
                f"{self.url}/{check.id}/",
                {"config": {"query": "SELECT 1"}, "description": "proposed change"},
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        check.refresh_from_db()
        assert check.config == concurrent_config
        assert check.fingerprint == concurrent_fingerprint
        assert check.description == ""
        assert check.definition_author == author

    def _suite_with_two_runs(self, allowed: DataWarehouseSavedQuery) -> DataQualitySuiteRun:
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=allowed.id
        )
        for check_type, config, name, referenced in (
            (CheckType.NOT_NULL, {}, "reads_only_the_parent", []),
            (CheckType.CUSTOM_SQL, {"query": "SELECT 1 FROM orders"}, "reads_the_denied_view", self._pinned(self.view)),
        ):
            check = DataQualityCheck.objects.for_team(self.team.id).create(
                team=self.team,
                name=name,
                subject_type=SubjectType.VIEW,
                saved_query_id=allowed.id,
                subject_name="customers",
                check_type=check_type,
                column_name="total" if check_type == CheckType.NOT_NULL else "",
                config=config,
                fingerprint=uuid4().hex,
            )
            api.record_check_run(
                self.team.id,
                suite_run=suite,
                quality_check=check,
                subject_type=SubjectType.VIEW,
                subject_uuid=allowed.id,
                subject_name="customers",
                check_type=check_type,
                check_config=config,
                referenced_subjects=referenced,
                check_fingerprint=check.fingerprint,
                status=CheckRunStatus.FAILED,
                failed_row_count=3,
                compiled_query="SELECT * FROM orders",
            )
        return suite

    @parameterized.expand(
        [
            ("denied_member", True, [CheckType.NOT_NULL]),
            ("allowed_member", False, [CheckType.CUSTOM_SQL, CheckType.NOT_NULL]),
        ]
    )
    def test_suite_check_runs_withhold_a_run_that_read_a_denied_subject(
        self, _name: str, deny: bool, expected_types: list[str]
    ) -> None:
        # A run carries its compiled query, failed-row count and observed value. A check on an allowed
        # parent whose custom_sql reads the denied "orders" would disclose all three here, which is
        # what the check-level routes refuse. The rest of the suite stays readable.
        allowed = self._make_view("customers")
        suite = self._suite_with_two_runs(allowed)
        if deny:
            self._deny_the_view()

        response = self.client.get(f"{self.suites_url}/{suite.id}/check_runs/")

        assert response.status_code == status.HTTP_200_OK
        assert sorted(row["check_type"] for row in response.json()) == sorted(expected_types)

    def test_a_suite_whose_run_read_a_denied_subject_is_withheld(self) -> None:
        # The suite row carries passed/failed/errored/skipped over every check it ran, while
        # check_runs hands back only the readable ones. Serving both names the withheld check's
        # outcome by subtraction, so the row with the counters is the one to hold back.
        allowed = self._make_view("customers")
        suite = self._suite_with_two_runs(allowed)
        self._deny_the_view()

        listed = self.client.get(self._runs_of(allowed.id))
        retrieved = self.client.get(f"{self.suites_url}/{suite.id}/")

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert listed.json()["results"] == []
        assert retrieved.status_code == status.HTTP_404_NOT_FOUND

    def test_a_run_whose_definition_is_unknown_is_judged_by_its_type(self) -> None:
        # Predating the pinned references, so there is nothing recorded to judge. A type that cannot
        # reach past its own subject read only the parent this surface already authorized; one that
        # can is withheld, since the current definition is not evidence of what the run executed.
        allowed = self._make_view("customers")
        suite = self._suite_with_two_runs(allowed)
        DataQualityCheckRun.objects.for_team(self.team.id).filter(suite_run=suite).update(
            check_config=None, referenced_subjects=None, quality_check=None
        )
        self._deny_the_view()

        response = self.client.get(f"{self.suites_url}/{suite.id}/check_runs/")

        assert response.status_code == status.HTTP_200_OK
        assert [row["check_type"] for row in response.json()] == [CheckType.NOT_NULL]

    @parameterized.expand([("relationships",), ("custom_sql",)])
    def test_deleting_a_referenced_subject_does_not_hand_its_history_over(self, check_type: str) -> None:
        # Deletion takes the denial with it: the denial set is rebuilt from the objects that still
        # exist, so a deleted subject stops looking denied. The run pinned what it read, and an
        # identity that no longer resolves is no proof the caller was allowed it.
        allowed = self._make_view("customers")
        config: dict = (
            {"query": "SELECT 1 FROM orders"}
            if check_type == CheckType.CUSTOM_SQL
            else {"to_subject_type": SubjectType.VIEW, "to_subject_uuid": str(self.view.id), "to_column": "id"}
        )
        check = DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            subject_type=SubjectType.VIEW,
            saved_query_id=allowed.id,
            subject_name="customers",
            check_type=check_type,
            column_name="" if check_type == CheckType.CUSTOM_SQL else "customer_id",
            config=config,
            fingerprint=uuid4().hex,
        )
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=allowed.id
        )
        api.record_check_run(
            self.team.id,
            suite_run=suite,
            quality_check=check,
            subject_type=SubjectType.VIEW,
            subject_uuid=allowed.id,
            subject_name="customers",
            check_type=check_type,
            check_config=config,
            referenced_subjects=self._pinned(self.view),
            check_fingerprint=check.fingerprint,
            status=CheckRunStatus.FAILED,
            failed_row_count=3,
            compiled_query="SELECT * FROM orders",
        )
        self._deny_the_view()
        self.view.delete()

        suite_runs = self.client.get(f"{self.suites_url}/{suite.id}/check_runs/")
        history = self.client.get(f"{self.url}/{check.id}/runs/")

        # The suite route filters, since it serves runs from many checks. The per-check route refuses,
        # since the one definition it serves is the one that cannot be established.
        assert suite_runs.status_code == status.HTTP_200_OK
        assert suite_runs.json() == []
        assert history.status_code == status.HTTP_403_FORBIDDEN

    def test_reusing_a_deleted_subjects_name_does_not_hand_its_history_over(self) -> None:
        # Deleting a view frees its name, so a member can create their own "orders" and make the name
        # resolve for them again. Judged by name, the run that read the denied "orders" would then
        # read as harmless and hand over its compiled query and failed-row count.
        allowed = self._make_view("customers")
        reads_orders = {"query": "SELECT 1 FROM orders"}
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=allowed.id
        )
        api.record_check_run(
            self.team.id,
            suite_run=suite,
            subject_type=SubjectType.VIEW,
            subject_uuid=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            check_config=reads_orders,
            referenced_subjects=self._pinned(self.view),
            check_fingerprint=uuid4().hex,
            status=CheckRunStatus.FAILED,
            failed_row_count=3,
            compiled_query="SELECT * FROM orders",
        )
        self._deny_the_view()
        self.view.delete()
        self._make_view("orders")

        response = self.client.get(f"{self.suites_url}/{suite.id}/check_runs/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    def test_a_run_that_read_an_allowed_subject_stays_visible_to_a_restricted_member(self) -> None:
        # Failing closed on identity must not swallow the history a restricted member may read: the
        # run pinned a view they are allowed, so being denied a different one changes nothing here.
        allowed = self._make_view("customers")
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=allowed.id
        )
        api.record_check_run(
            self.team.id,
            suite_run=suite,
            subject_type=SubjectType.VIEW,
            subject_uuid=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            check_config={"query": "SELECT 1 FROM customers"},
            referenced_subjects=self._pinned(allowed),
            check_fingerprint=uuid4().hex,
            status=CheckRunStatus.FAILED,
            failed_row_count=3,
        )
        self._deny_the_view()

        response = self.client.get(f"{self.suites_url}/{suite.id}/check_runs/")

        assert response.status_code == status.HTTP_200_OK
        assert [row["check_type"] for row in response.json()] == [CheckType.CUSTOM_SQL]

    def test_a_readable_run_does_not_name_a_check_the_member_may_no_longer_see(self) -> None:
        # The run pinned an allowed view, so its history stays readable -- but the name on its check
        # is present tense, and the check now reads the denied "orders". Serving the name hands over
        # what a teammate called a check this member is no longer shown.
        allowed = self._make_view("customers")
        check = DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            name="nightly_customers_audit",
            subject_type=SubjectType.VIEW,
            saved_query_id=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            config={"query": "SELECT 1 FROM customers"},
            fingerprint=uuid4().hex,
        )
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=allowed.id
        )
        api.record_check_run(
            self.team.id,
            suite_run=suite,
            quality_check=check,
            subject_type=SubjectType.VIEW,
            subject_uuid=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            check_config={"query": "SELECT 1 FROM customers"},
            referenced_subjects=self._pinned(allowed),
            check_fingerprint=check.fingerprint,
            status=CheckRunStatus.FAILED,
            failed_row_count=3,
        )
        DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id).update(
            config={"query": "SELECT 1 FROM orders"}
        )
        self._deny_the_view()

        response = self.client.get(f"{self.suites_url}/{suite.id}/check_runs/")

        assert response.status_code == status.HTTP_200_OK
        assert [row["check_type"] for row in response.json()] == [CheckType.CUSTOM_SQL]
        assert [row["check_name"] for row in response.json()] == [None]

    def test_a_deleted_declared_subject_withholds_its_history_from_a_restricted_member(self) -> None:
        # Deleting a subject takes its denial with it, so nothing left can show the caller was
        # allowed it. The run, its suite, and the check all fall out until retention deletes them.
        temp = self._make_view("temp_orders")
        check = DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            subject_type=SubjectType.VIEW,
            saved_query_id=temp.id,
            subject_name="temp_orders",
            check_type=CheckType.NOT_NULL,
            column_name="id",
            fingerprint=uuid4().hex,
        )
        suite = DataQualitySuiteRun.objects.for_team(self.team.id).create(
            team=self.team, trigger="manual", subject_type=SubjectType.VIEW, subject_uuid=temp.id
        )
        api.record_check_run(
            self.team.id,
            suite_run=suite,
            quality_check=check,
            subject_type=SubjectType.VIEW,
            subject_uuid=temp.id,
            subject_name="temp_orders",
            check_type=CheckType.NOT_NULL,
            check_config={},
            referenced_subjects=[],
            check_fingerprint=check.fingerprint,
            status=CheckRunStatus.FAILED,
            failed_row_count=3,
        )
        self._deny_the_view()
        temp_id = temp.id
        temp.delete()

        assert self.client.get(self._checks_of(temp_id)).status_code == status.HTTP_403_FORBIDDEN
        assert self.client.get(self._runs_of(temp_id)).status_code == status.HTTP_403_FORBIDDEN

    def test_a_restricted_member_loses_an_orphaned_checks_row_from_the_project_list(self) -> None:
        # An orphan has no subject left to prove access against, so it fails closed for a member who
        # can be object-denied -- even when nothing is currently denied to them.
        temp = self._make_view("temp_orders")
        DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            subject_type=SubjectType.VIEW,
            saved_query_id=temp.id,
            subject_name="temp_orders",
            check_type=CheckType.NOT_NULL,
            column_name="id",
            fingerprint=uuid4().hex,
        )
        self._deny_the_view()
        self.view.delete()
        temp.delete()

        listed = self.client.get(f"/api/projects/{self.team.id}/data_quality_checks/")

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert listed.json()["results"] == []

    def test_a_failure_building_the_readable_set_refuses_rather_than_leaks(self) -> None:
        # The snapshot walks every saved query; one malformed definition must not 500 the surface,
        # and must not fall through to serving rows it could not authorize.
        self._create_check()
        self._deny_the_view()

        with patch(
            "products.data_quality.backend.logic.subject_access.readable_subjects",
            side_effect=RuntimeError("boom"),
        ):
            response = self.client.get(f"{self.url}/")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand(
        [
            ("run", lambda self, url, check: self.client.post(f"{url}/{check.id}/run/")),
            (
                "run_subject",
                lambda self, url, check: self.client.post(
                    f"{self.suites_url}/", self._subject_of(check.saved_query_id)
                ),
            ),
            ("runs", lambda self, url, check: self.client.get(f"{url}/{check.id}/runs/")),
        ]
    )
    def test_a_denied_referenced_subject_blocks_triggering_and_reading_history(self, _name, call) -> None:
        # The parent subject stays allowed, so the check is visible -- but its custom_sql reads the
        # denied "orders". Triggering it (run, run_all) and reading its run history (runs, which
        # exposes counts from past executions) gate on every subject it references, not just the parent.
        allowed = self._make_view("customers")
        check = DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            subject_type=SubjectType.VIEW,
            saved_query_id=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            config={"query": "SELECT 1 FROM orders"},
            fingerprint=uuid4().hex,
        )
        self._deny_the_view()

        assert call(self, self.url, check).status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand(
        [
            ("retrieve", lambda self, url, check: self.client.get(f"{url}/{check.id}/")),
            ("destroy", lambda self, url, check: self.client.delete(f"{url}/{check.id}/")),
        ]
    )
    def test_a_denied_referenced_subject_blocks_direct_detail_actions(self, _name, call) -> None:
        allowed = self._make_view("customers")
        check = DataQualityCheck.objects.for_team(self.team.id).create(
            team=self.team,
            subject_type=SubjectType.VIEW,
            saved_query_id=allowed.id,
            subject_name="customers",
            check_type=CheckType.CUSTOM_SQL,
            config={"query": "SELECT 1 FROM orders"},
            fingerprint=uuid4().hex,
        )
        self._deny_the_view()

        response = call(self, self.url, check)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert DataQualityCheck.objects.for_team(self.team.id).filter(id=check.id, deleted=False).exists()

    @parameterized.expand(
        [
            ("create", lambda self, check: self.client.post(f"{self.url}/", self._payload(column_name="total"))),
            ("run", lambda self, check: self.client.post(f"{self.url}/{check.id}/run/")),
            ("run_all", lambda self, check: self.client.post(f"{self.suites_url}/", self.subject)),
            ("runs", lambda self, check: self.client.get(f"{self.url}/{check.id}/runs/")),
            ("list", lambda self, check: self.client.get(f"{self.url}/")),
            ("retrieve", lambda self, check: self.client.get(f"{self.url}/{check.id}/")),
            ("health", lambda self, check: self.client.get(f"{self.url}/health/")),
            ("subjects", lambda self, check: self.client.get(f"{self.url}/subjects/")),
            ("suite_runs_list", lambda self, check: self.client.get(self._runs_of(self.view.id))),
        ]
    )
    def test_query_denied_members_cannot_author_execute_or_read_check_outcomes(self, _name: str, call) -> None:
        # A check executes HogQL and its result columns are a count oracle over warehouse rows, and
        # reading a check back or its health rollup exposes the same counts one step removed, so
        # warehouse access alone must not be enough for any of them.
        check = self._create_check()
        AccessControl.objects.create(team=self.team, resource="query", access_level="none")
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL, "name": "access"}]
        self.organization.save()

        assert call(self, check).status_code == status.HTTP_403_FORBIDDEN

    @parameterized.expand([("get",), ("patch",)])
    def test_a_subject_that_runs_on_its_data_cannot_be_scheduled(self, method: str) -> None:
        self._create_check()

        response = (
            self.client.patch(f"{self.url}/schedule/", self.subject)
            if method == "patch"
            else self.client.get(f"{self.url}/schedule/?{self._subject_query(self.view.id)}")
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["attr"] == "subject_type"

    def test_a_posthog_table_takes_checks_a_schedule_and_a_window(self) -> None:
        events = by_name("events")
        assert events is not None
        subject = {"subject_type": SubjectType.POSTHOG_TABLE, "subject_uuid": str(events.id)}

        with self.captureOnCommitCallbacks(execute=True):
            created = self.client.post(
                f"{self.url}/",
                {**subject, "check_type": CheckType.NOT_NULL, "column_name": "distinct_id", "config": {}},
            )

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        assert created.json()["subject_uuid"] == str(events.id)
        assert created.json()["subject_name"] == "events"
        check = DataQualityCheck.objects.for_team(self.team.id).get(id=created.json()["id"])
        assert check.posthog_table == "events"

        windowed = self.client.post(
            f"{self.url}/",
            {
                **subject,
                "check_type": CheckType.NOT_NULL,
                "column_name": "distinct_id",
                "config": {"lookback_hours": 24},
            },
        )
        assert windowed.status_code == status.HTTP_201_CREATED, windowed.json()
        assert windowed.json()["id"] != created.json()["id"]

        assert [
            row["subject_uuid"]
            for row in self.client.get(self._checks_of(events.id, SubjectType.POSTHOG_TABLE)).json()["results"]
        ] == [
            str(events.id),
            str(events.id),
        ]
        assert self.client.get(
            f"{self.url}/schedule/?{self._subject_query(events.id, SubjectType.POSTHOG_TABLE)}"
        ).status_code in (
            status.HTTP_200_OK,
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    @parameterized.expand(
        [
            ("json_path", "properties.$browser", status.HTTP_201_CREATED),
            ("join_path", "person.properties.email", status.HTTP_400_BAD_REQUEST),
            ("lazy_table", "pdi.person_id", status.HTTP_400_BAD_REQUEST),
            ("unknown_column", "stripe_customer", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_a_posthog_table_check_names_only_a_column_it_can_select(
        self, _name: str, column_name: str, expected: int
    ) -> None:
        events = by_name("events")
        assert events is not None

        response = self.client.post(
            f"{self.url}/",
            {
                "subject_type": SubjectType.POSTHOG_TABLE,
                "subject_uuid": str(events.id),
                "check_type": CheckType.NOT_NULL,
                "column_name": column_name,
                "config": {},
            },
        )

        assert response.status_code == expected, response.json()

    def test_a_relationships_target_on_a_posthog_table_names_only_a_column_it_can_select(self) -> None:
        events = by_name("events")
        assert events is not None

        response = self.client.post(
            f"{self.url}/",
            self._payload(
                check_type=CheckType.RELATIONSHIPS,
                column_name="customer_id",
                config={
                    "to_subject_type": SubjectType.POSTHOG_TABLE,
                    "to_subject_uuid": str(events.id),
                    "to_column": "person.id",
                },
            ),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_a_restricted_member_still_lists_and_runs_a_posthog_table_check(self) -> None:
        events = by_name("events")
        assert events is not None
        check = self._create_check(
            subject_type=SubjectType.POSTHOG_TABLE, subject_uuid=str(events.id), column_name="distinct_id"
        )
        self._deny_the_view()

        listed = self.client.get(self._checks_of(events.id, SubjectType.POSTHOG_TABLE))
        health = self.client.get(f"{self.url}/health/")
        with patch(START_SUITE, return_value=MagicMock(start_workflow=AsyncMock())) as connect:
            started = self.client.post(f"{self.suites_url}/", {})

        assert [row["id"] for row in listed.json()["results"]] == [str(check.id)]
        assert [row["subject_uuid"] for row in health.json()] == [str(events.id)]
        assert started.status_code == status.HTTP_200_OK, started.content
        assert connect.return_value.start_workflow.call_args.args[1]["check_ids"] == [str(check.id)]

    def test_running_a_posthog_table_subject_hands_the_worker_its_selector(self) -> None:
        # Without the selector the worker reads the suite as naming nothing and runs none of the
        # subject's checks, while still reporting the run as finished.
        events = by_name("events")
        assert events is not None

        with patch(START_SUITE) as connect:
            connect.return_value.start_workflow = AsyncMock()
            suite = checks_logic.start_check_suite(
                team=self.team,
                user=self.user,
                subject_type=SubjectType.POSTHOG_TABLE,
                subject_uuids=[str(events.id)],
            )

        assert suite.subject_uuid == str(events.id)
        assert connect.return_value.start_workflow.call_args.args[1]["posthog_table_ids"] == [str(events.id)]

    def test_a_window_is_refused_on_a_subject_with_no_time_column(self) -> None:
        response = self.client.post(f"{self.url}/", self._payload(config={"lookback_hours": 24}))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "lookback_hours" in response.json()["detail"]

    def test_a_target_window_is_refused_on_a_target_with_no_time_column(self) -> None:
        response = self.client.post(
            f"{self.url}/",
            self._payload(
                check_type=CheckType.RELATIONSHIPS,
                config={
                    "to_subject_type": SubjectType.VIEW,
                    "to_subject_uuid": str(self.view.id),
                    "to_column": "id",
                    "to_lookback_hours": 24,
                },
            ),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "to_lookback_hours" in response.json()["detail"]

    def test_the_check_type_catalog_needs_no_access_to_any_subject(self) -> None:
        self._deny_the_view()

        response = self.client.get(f"{self.url}/check_types/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert {row["check_type"] for row in response.json()}

    def test_another_projects_checks_are_not_visible(self) -> None:
        check = self._create_check()
        other_team = self.create_team_with_organization(self.organization)

        response = self.client.get(f"/api/projects/{other_team.id}/data_quality_checks/{check.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_the_materialization_gate_round_trips(self) -> None:
        url = self._gate_url()

        assert self.client.get(url).json() == {"gate_materialization_on_checks": False}

        patched = self.client.patch(url, {"gate_materialization_on_checks": True})

        assert patched.status_code == status.HTTP_200_OK
        assert patched.json() == {"gate_materialization_on_checks": True}
        assert self.client.get(url).json() == {"gate_materialization_on_checks": True}

    def test_writing_the_team_wide_gate_needs_resource_level_editor_access(self) -> None:
        # The gate is a project-wide setting, so an object-level editor grant on a single view must
        # not be enough to flip it -- writing needs resource-level warehouse editor access. Reading
        # stays open to a warehouse viewer.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(team=self.team, resource="warehouse_objects", access_level="viewer")
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_view",
            resource_id=str(self.view.id),
            organization_member=self.organization_membership,
            access_level="editor",
        )
        url = self._gate_url()

        assert self.client.get(url).status_code == status.HTTP_200_OK
        assert self.client.patch(url, {"gate_materialization_on_checks": True}).status_code == status.HTTP_403_FORBIDDEN
