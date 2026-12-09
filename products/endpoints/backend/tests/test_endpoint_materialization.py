from datetime import timedelta
from typing import Any

import pytest
import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import pytest_asyncio
from asgiref.sync import sync_to_async
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.response import Response

from posthog.hogql.errors import QueryError
from posthog.hogql.query import execute_hogql_query

from posthog.constants import RETENTION_FIRST_EVER_OCCURRENCE, TREND_FILTER_TYPE_EVENTS, AvailableFeature
from posthog.models import OrganizationMembership
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team_revenue_analytics_config import TeamRevenueAnalyticsConfig
from posthog.sync import database_sync_to_async

from products.access_control.backend.facade.testing import create_access_control
from products.data_modeling.backend.facade.api import (
    UnsatisfiableFrequencyError,
    clamp_dag_targets_to_plan_floor,
    get_declared_target,
    set_declared_target,
    sync_saved_query_to_dag,
)
from products.data_modeling.backend.facade.models import DAG, DataModelingJob, DataWarehouseSavedQuery, Node
from products.endpoints.backend.insight_transformers import transform_materialized_insight_response
from products.endpoints.backend.logic.execution import EndpointExecutionService
from products.endpoints.backend.logic.materialization import (
    EndpointMaterializationService,
    OrphanedEndpointSavedQueryError,
    prepare_executable_query,
)
from products.endpoints.backend.materialization_transforms import MaterializationNotSupportedError, build_endpoint_hogql
from products.endpoints.backend.models import Endpoint, EndpointVersion
from products.endpoints.backend.rate_limit import is_endpoint_materialization_ready, set_endpoint_materialization_ready
from products.endpoints.backend.tests.conftest import create_endpoint_with_version
from products.warehouse_sources.backend.facade.models import DataWarehouseTable

pytestmark = [pytest.mark.django_db]


class TestEndpointMaterialization(ClickhouseTestMixin, APIBaseTest):
    """Test suite for materialized endpoints."""

    ENDPOINT = "endpoints"

    def setUp(self):
        super().setUp()
        self.sample_hogql_query = {
            "kind": "HogQLQuery",
            "query": "SELECT event, distinct_id FROM events WHERE event = '$pageview' LIMIT 100",
        }
        # The DAG node exists by scheduling time, so the v2 lookup would hit Temporal for real.
        self.v2_dag_ids_patcher = mock.patch(
            "products.data_modeling.backend.schedule.get_v2_scheduled_dag_ids",
            side_effect=lambda candidate_dag_ids=None, **_kwargs: set(candidate_dag_ids or []),
        )
        self.mock_v2_dag_ids = self.v2_dag_ids_patcher.start()

    def tearDown(self):
        self.v2_dag_ids_patcher.stop()
        super().tearDown()

    def _trends_query(self, **overrides: Any) -> dict[str, Any]:
        query: dict[str, Any] = {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview"}],
            "dateRange": {"date_from": "-7d"},
        }
        query.update(overrides)
        return query

    @mock.patch("posthog.event_usage.posthoganalytics.capture")
    def test_enable_materialization_creates_saved_query(self, mock_capture: mock.Mock) -> None:
        # Create an endpoint with version
        endpoint = create_endpoint_with_version(
            name="test_materialized_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        version = endpoint.versions.first()

        # Verify no saved_query exists yet
        self.assertIsNone(version.saved_query)

        # Update endpoint to enable materialization
        updated_data = {
            "is_materialized": True,
            "data_freshness_seconds": 86400,
        }

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/", updated_data, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        response_data = response.json()
        # is_materialized is derived from saved_query.table_id, which is only set after Temporal runs
        # At this point, saved_query exists but table_id is not yet set
        self.assertFalse(response_data["is_materialized"])

        # Verify SavedQuery was created on version
        version.refresh_from_db()
        self.assertIsNotNone(version.saved_query)
        saved_query = version.saved_query
        assert saved_query is not None
        # Per-version naming: {endpoint_name}_v{version}
        self.assertEqual(saved_query.name, f"{endpoint.name}_v{version.version}")
        self.assertEqual(saved_query.query, version.query)
        self.assertTrue(saved_query.is_materialized)
        self.assertEqual(saved_query.origin, DataWarehouseSavedQuery.Origin.ENDPOINT)
        self.assertEqual(get_declared_target(Node.objects.get(saved_query=saved_query)), timedelta(hours=24))
        view_events = [
            call for call in mock_capture.call_args_list if call.kwargs.get("event") in {"view created", "view updated"}
        ]
        self.assertEqual(view_events, [])

    def test_enable_materialization_drops_the_cached_throttle_snapshot(self):
        endpoint = create_endpoint_with_version(
            name="throttle_snapshot_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        set_endpoint_materialization_ready(self.team.pk, endpoint.name, False)
        set_endpoint_materialization_ready(self.team.pk, endpoint.name, False, version=1)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        # A snapshot cached before the enable would hold the inline rate until it expired.
        self.assertIsNone(is_endpoint_materialization_ready(self.team.pk, endpoint.name))
        self.assertIsNone(is_endpoint_materialization_ready(self.team.pk, endpoint.name, version=1))

    def test_create_with_materialization_enabled_schedules_saved_query(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/",
            {
                "name": "materialized-on-create",
                "query": self.sample_hogql_query,
                "is_materialized": True,
                "data_freshness_seconds": 86400,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertTrue(response.json()["materialization"]["enabled"])
        self.assertFalse(response.json()["materialization"]["ready"])
        version = EndpointVersion.objects.get(endpoint__team=self.team, endpoint__name="materialized-on-create")
        self.assertIsNotNone(version.saved_query_id)
        assert version.saved_query is not None
        self.assertTrue(version.saved_query.is_materialized)

    def test_create_scheduler_failure_returns_server_error_and_rolls_back(self):
        with mock.patch.object(
            EndpointMaterializationService,
            "enable_materialization",
            side_effect=APIException("scheduler unavailable"),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/",
                {
                    "name": "materialization-scheduler-failure",
                    "query": self.sample_hogql_query,
                    "is_materialized": True,
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertFalse(EndpointVersion.objects.filter(endpoint__name="materialization-scheduler-failure").exists())

    def test_unsatisfiable_freshness_rolls_back_the_whole_enable(self):
        # if scheduling rejects the chosen freshness (finer than an upstream source can deliver),
        # the enable must unwind completely — no dangling saved query, version link, or DAG node
        # left behind with no schedule; the request just 400s
        endpoint = create_endpoint_with_version(
            name="rollback_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        version = endpoint.versions.first()
        assert version is not None

        with mock.patch.object(
            DataWarehouseSavedQuery,
            "schedule_materialization",
            side_effect=UnsatisfiableFrequencyError("15min is finer than the 24h upstream source"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, "data_freshness_seconds": 86400},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        version.refresh_from_db()
        self.assertIsNone(version.saved_query)
        self.assertFalse(
            DataWarehouseSavedQuery.objects.filter(team=self.team, name=f"{endpoint.name}_v{version.version}").exists()
        )

    def test_refused_freshness_change_keeps_the_previous_freshness(self):
        endpoint = create_endpoint_with_version(
            name="refused_freshness_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        with mock.patch.object(
            DataWarehouseSavedQuery,
            "schedule_materialization",
            side_effect=UnsatisfiableFrequencyError("15min is finer than the 24h upstream source"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"data_freshness_seconds": 900},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        version = EndpointVersion.objects.get(endpoint=endpoint, version=1)
        assert version.saved_query is not None
        self.assertEqual(version.data_freshness_seconds, 86400)
        self.assertEqual(get_declared_target(Node.objects.get(saved_query=version.saved_query)), timedelta(hours=24))

    @parameterized.expand([(86400,), (2592000,)])
    def test_node_target_controls_api_freshness_and_metadata_updates(self, node_target_seconds):
        endpoint = create_endpoint_with_version(
            name="seeded_daily_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 21600},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        version = EndpointVersion.objects.get(endpoint=endpoint, version=1)
        node_target = timedelta(seconds=node_target_seconds)
        set_declared_target(Node.objects.get(saved_query=version.saved_query), node_target)

        response = self.client.get(f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["data_freshness_seconds"], node_target_seconds)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"description": "Updated description"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["data_freshness_seconds"], node_target_seconds)
        self.assertEqual(get_declared_target(Node.objects.get(saved_query=version.saved_query)), node_target)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"data_freshness_seconds": node_target_seconds},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["data_freshness_seconds"], node_target_seconds)

    def test_materialized_freshness_update_does_not_write_the_cache_ttl(self):
        endpoint = create_endpoint_with_version(
            name="node_freshness_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 21600},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        version = endpoint.get_version()
        previous_cache_ttl = version.cache_ttl_seconds

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"data_freshness_seconds": 43200},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["data_freshness_seconds"], 43200)
        version.refresh_from_db()
        self.assertEqual(version.cache_ttl_seconds, previous_cache_ttl)
        self.assertEqual(get_declared_target(Node.objects.get(saved_query=version.saved_query)), timedelta(hours=12))
        activity = ActivityLog.objects.filter(
            team_id=self.team.pk, item_id=str(endpoint.id), scope="EndpointVersion", activity="version_updated"
        ).latest("created_at")
        assert activity.detail is not None
        self.assertIn(
            {
                "type": "EndpointVersion",
                "action": "changed",
                "field": "data_freshness_seconds",
                "before": 21600,
                "after": 43200,
            },
            activity.detail["changes"],
        )

    @parameterized.expand(
        [
            (None, 43200, {"is_materialized": False}, False),
            (900, 900, {"is_materialized": False}, False),
            (900, 900, {"is_active": False, "version": 1}, False),
            (None, 900, {"is_materialized": False}, True),
        ]
    )
    def test_disabling_materialization_preserves_or_updates_freshness(
        self, requested_freshness, expected_freshness, update, rewritten_to_plan_floor
    ):
        endpoint = create_endpoint_with_version(
            name="disabled_node_freshness",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        version = endpoint.get_version()
        node = Node.objects.get(saved_query=version.saved_query)
        if rewritten_to_plan_floor:
            set_declared_target(node, timedelta(minutes=15))
            self.organization.available_product_features = [
                {"key": AvailableFeature.DATA_MODELING_REFRESH_INTERVAL, "name": "Refresh interval", "limit": 720}
            ]
            self.organization.save(update_fields=["available_product_features"])
            with (
                mock.patch(
                    "products.data_modeling.backend.logic.refresh_floor.feature_enabled_or_false", return_value=True
                ),
                mock.patch("products.data_modeling.backend.logic.schedule_reconcile.reconcile_dag_schedules"),
                mock.patch("products.data_modeling.backend.logic.schedule_reconcile.ph_background_capture"),
            ):
                self.assertEqual(clamp_dag_targets_to_plan_floor(self.team.pk, str(node.dag_id)), 1)
        else:
            set_declared_target(node, timedelta(hours=12))
        update = dict(update)
        if requested_freshness is not None:
            update["data_freshness_seconds"] = requested_freshness

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/", update, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["data_freshness_seconds"], expected_freshness)
        version.refresh_from_db()
        self.assertIsNone(version.saved_query_id)
        self.assertEqual(version.cache_ttl_seconds, expected_freshness)

    def test_response_reports_a_plan_floor_rewrite_until_a_new_freshness_is_saved(self):
        endpoint = create_endpoint_with_version(
            name="plan_floor_rewrite", team=self.team, query=self.sample_hogql_query, created_by=self.user
        )
        url = f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/"
        response = self.client.patch(url, {"is_materialized": True, "data_freshness_seconds": 900}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertIsNone(response.json()["plan_clamp"])
        node = Node.objects.get(saved_query=endpoint.get_version().saved_query)
        self.organization.available_product_features = [
            {"key": AvailableFeature.DATA_MODELING_REFRESH_INTERVAL, "name": "Refresh interval", "limit": 360}
        ]
        self.organization.save(update_fields=["available_product_features"])

        with (
            mock.patch(
                "products.data_modeling.backend.logic.refresh_floor.feature_enabled_or_false", return_value=True
            ),
            mock.patch("products.data_modeling.backend.logic.schedule_reconcile.reconcile_dag_schedules"),
            mock.patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"),
            mock.patch("products.data_modeling.backend.logic.schedule_reconcile.ph_background_capture"),
        ):
            self.assertEqual(clamp_dag_targets_to_plan_floor(self.team.pk, str(node.dag_id)), 1)
            rewritten = self.client.get(url).json()
            resaved = self.client.patch(url, {"data_freshness_seconds": 86400}, format="json")

        self.assertEqual(
            (rewritten["data_freshness_seconds"], rewritten["plan_clamp"]["previous_data_freshness_seconds"]),
            (21600, 900),
        )
        self.assertEqual(rewritten["plan_clamp"]["plan_floor_seconds"], 21600)
        self.assertEqual(resaved.status_code, status.HTTP_200_OK, resaved.json())
        self.assertIsNone(resaved.json()["plan_clamp"])

    def test_new_version_inherits_the_node_target(self):
        endpoint = create_endpoint_with_version(
            name="inherited_node_freshness",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        version = endpoint.get_version()
        set_declared_target(Node.objects.get(saved_query=version.saved_query), timedelta(hours=12))

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"query": {"kind": "HogQLQuery", "query": "SELECT count() FROM events"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["data_freshness_seconds"], 43200)
        new_version = endpoint.get_version()
        self.assertEqual(new_version.version, 2)
        self.assertEqual(new_version.data_freshness_seconds, 43200)

    @parameterized.expand([(True,), (False,)])
    def test_node_target_change_invalidates_readiness_after_commit(self, has_endpoint_link):
        endpoint = create_endpoint_with_version(
            name="node_freshness_cache",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        version = endpoint.get_version()
        node = Node.objects.get(saved_query=version.saved_query)
        if not has_endpoint_link:
            node.properties.pop("endpoint", None)
            node.save(update_fields=["properties"])
        set_endpoint_materialization_ready(self.team.pk, endpoint.name, True)
        set_endpoint_materialization_ready(self.team.pk, endpoint.name, True, version=1)

        with self.captureOnCommitCallbacks(execute=True):
            set_declared_target(node, timedelta(hours=12))
            self.assertTrue(is_endpoint_materialization_ready(self.team.pk, endpoint.name))
            self.assertTrue(is_endpoint_materialization_ready(self.team.pk, endpoint.name, version=1))

        self.assertIsNone(is_endpoint_materialization_ready(self.team.pk, endpoint.name))
        self.assertIsNone(is_endpoint_materialization_ready(self.team.pk, endpoint.name, version=1))

    def test_enable_fails_as_a_request_error_when_the_dag_sync_leaves_no_node(self):
        # the endpoint path swallows a dag sync failure, and scheduling then disables itself rather
        # than raising, so without a check the enable reports success on an endpoint that nothing
        # will ever refresh. an unresolvable dependency is the author's to fix, so it must not
        # report as a server error and page on-call
        DAG.objects.create(team=self.team, name="Default")
        self.mock_v2_dag_ids.side_effect = lambda candidate_dag_ids=None: set(candidate_dag_ids or [])
        endpoint = create_endpoint_with_version(
            name="nodeless_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        version = endpoint.versions.first()
        assert version is not None

        with mock.patch(
            "products.endpoints.backend.logic.materialization.sync_saved_query_to_dag",
            side_effect=Exception("dependency resolution failed"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, "data_freshness_seconds": 86400},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        version.refresh_from_db()
        self.assertIsNone(version.saved_query)

    def test_data_freshness_updates_node_target(self):
        # Create and materialize an endpoint
        endpoint = create_endpoint_with_version(
            name="test_sync_frequency",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )
        version = endpoint.versions.first()

        # Enable materialization with 24-hour frequency
        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 86400,
            },
            format="json",
        )

        version.refresh_from_db()
        saved_query = version.saved_query
        assert saved_query is not None
        node = Node.objects.get(saved_query=saved_query)
        self.assertEqual(get_declared_target(node), timedelta(hours=24))

        # Update to 12-hour frequency
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 43200,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        saved_query.refresh_from_db()
        node.refresh_from_db()
        self.assertEqual(get_declared_target(node), timedelta(hours=12))

        # Update to 1-hour frequency
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 3600,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        saved_query.refresh_from_db()
        node.refresh_from_db()
        self.assertEqual(get_declared_target(node), timedelta(hours=1))

        # Update to 30-minute frequency
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 1800,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        saved_query.refresh_from_db()
        node.refresh_from_db()
        self.assertEqual(get_declared_target(node), timedelta(minutes=30))

        # Update to 15-minute frequency (the new floor)
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 900,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        saved_query.refresh_from_db()
        node.refresh_from_db()
        self.assertEqual(get_declared_target(node), timedelta(minutes=15))

    @parameterized.expand(
        [
            ("1min", 60),
            ("5min", 300),
            ("14min", 840),
        ]
    )
    def test_data_freshness_off_bucket_rejected_on_create(self, _name, data_freshness_seconds):
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/",
            {
                "name": f"test_freq_{_name}",
                "query": self.sample_hogql_query,
                "data_freshness_seconds": data_freshness_seconds,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Data freshness must be one of", str(response.json()))

    @parameterized.expand(
        [
            ("1min", 60),
            ("5min", 300),
            ("14min", 840),
        ]
    )
    def test_data_freshness_off_bucket_rejected_on_update(self, _name, data_freshness_seconds):
        endpoint = create_endpoint_with_version(
            name=f"test_freq_update_{_name}",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": data_freshness_seconds,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Data freshness must be one of", str(response.json()))

    def test_disable_materialization_removes_saved_query(self):
        """Test that disabling materialization removes the SavedQuery."""
        # Create and materialize an endpoint
        endpoint = create_endpoint_with_version(
            name="test_disable_materialization",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )
        version = endpoint.versions.first()

        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 86400,
            },
            format="json",
        )

        version.refresh_from_db()
        self.assertIsNotNone(version.saved_query)
        assert version.saved_query is not None
        saved_query_id = version.saved_query.id

        # Disable materialization
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": False},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertFalse(response_data["is_materialized"])

        # Verify saved_query is removed from version
        version.refresh_from_db()
        self.assertIsNone(version.saved_query)

        # Verify SavedQuery is soft-deleted
        saved_query = DataWarehouseSavedQuery.objects.get(id=saved_query_id)
        self.assertTrue(saved_query.deleted)

        # The endpoint's history tab filters on the endpoint id, so both toggles must be logged there too.
        endpoint_history = ActivityLog.objects.filter(
            team_id=self.team.id, scope__in=["Endpoint", "EndpointVersion"], item_id=str(endpoint.id)
        ).values_list("activity", flat=True)
        self.assertIn("materialization_enabled", endpoint_history)
        self.assertIn("materialization_disabled", endpoint_history)
        model_history = ActivityLog.objects.filter(
            team_id=self.team.id, scope="DataWarehouseSavedQuery", item_id=str(saved_query_id)
        ).values_list("activity", flat=True)
        self.assertIn("materialization_disabled", model_history)

    def test_cannot_materialize_query_with_invalid_variables(self):
        """Test that queries with invalid variable metadata cannot be materialized."""
        endpoint = create_endpoint_with_version(
            name="test_variables",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT * FROM events WHERE event = {variables.event_name}",
                # Missing code_name which is required for materialization
                "variables": {"event_name": {"value": "$pageview"}},
            },
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 86400,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Should indicate variable metadata issue
        self.assertIn("Cannot materialize endpoint", response.json()["detail"])

    def test_enable_materialization_user_query_error_returns_400(self):
        endpoint = create_endpoint_with_version(
            name="test_hogql_error",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        with mock.patch.object(
            EndpointMaterializationService,
            "_enable_materialization_inner",
            autospec=True,
            side_effect=QueryError("Unresolved placeholder: {variables.event_id}"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, "data_freshness_seconds": 86400},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("Unresolved placeholder", str(response.json()))

    @parameterized.expand(
        [
            (
                "legacy_breakdown_type",
                {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                    "dateRange": {"date_from": "-7d"},
                    "breakdownFilter": {"breakdown_type": "cohort", "breakdown": 123},
                },
            ),
            (
                "new_breakdowns_cohort",
                {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                    "dateRange": {"date_from": "-7d"},
                    "breakdownFilter": {"breakdowns": [{"type": "cohort", "property": 123}]},
                },
            ),
        ]
    )
    def test_cannot_materialize_trends_with_cohort_breakdown(self, _name, query):
        """Cohort breakdowns produce UNION ALL across cohorts, which inject_series_index
        would tag as separate series — causing a mismatch loop at read time. Block upfront."""
        endpoint = create_endpoint_with_version(
            name=f"test_cohort_breakdown_{_name}",
            team=self.team,
            query=query,
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 86400,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Cohort breakdowns are not supported", response.json()["detail"])

    @parameterized.expand(
        [
            (
                "lifecycle",
                {
                    "kind": "LifecycleQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                    "dateRange": {"date_from": "-7d"},
                    "interval": "day",
                },
            ),
            (
                "retention",
                {
                    "kind": "RetentionQuery",
                    "dateRange": {"date_from": "2025-01-01", "date_to": "2025-01-08"},
                    "retentionFilter": {
                        "period": "Day",
                        "totalIntervals": 7,
                        "retentionType": RETENTION_FIRST_EVER_OCCURRENCE,
                        "targetEntity": {
                            "id": "$user_signed_up",
                            "name": "$user_signed_up",
                            "type": TREND_FILTER_TYPE_EVENTS,
                        },
                        "returningEntity": {"id": "$pageview", "name": "$pageview", "type": "events"},
                    },
                },
            ),
        ]
    )
    def test_can_materialize_allowed_insight_query(self, _name: str, query: dict[str, Any]) -> None:
        endpoint = create_endpoint_with_version(
            name=f"test_{_name}_query",
            team=self.team,
            query=query,
            created_by=self.user,
        )
        version = endpoint.versions.first()
        assert version is not None

        can_materialize, reason = version.can_materialize()
        self.assertTrue(can_materialize, reason)

        runner = mock.Mock()
        runner.query = object()
        materialized_result: dict[str, Any] = {"results": []}
        with mock.patch(
            "products.endpoints.backend.insight_transformers.get_query_runner",
            return_value=runner,
        ):
            transform_materialized_insight_response(
                materialized_result,
                query,
                self.team,
                now=timezone.now(),
            )
        self.assertEqual(materialized_result["results"], [])

    @parameterized.expand(
        [
            (
                "stickiness",
                {
                    "kind": "StickinessQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                    "dateRange": {"date_from": "-7d"},
                    "interval": "day",
                },
            ),
            (
                "paths",
                {
                    "kind": "PathsQuery",
                    "pathsFilter": {
                        "includeEventTypes": ["$pageview"],
                    },
                },
            ),
            (
                "funnels",
                {
                    "kind": "FunnelsQuery",
                    "series": [
                        {"kind": "EventsNode", "event": "$pageview"},
                        {"kind": "EventsNode", "event": "$pageleave"},
                    ],
                    "funnelsFilter": {"funnelVizType": "steps"},
                },
            ),
        ]
    )
    def test_cannot_materialize_disallowed_query(self, _name, query):
        endpoint = create_endpoint_with_version(
            name=f"test_{_name}_query",
            team=self.team,
            query=query,
            created_by=self.user,
        )
        version = endpoint.versions.first()
        can_materialize, reason = version.can_materialize()
        self.assertFalse(can_materialize)
        self.assertIn(query["kind"], reason)

    def test_materialization_status_in_response(self):
        """Test that materialization status is included in endpoint response."""
        endpoint = create_endpoint_with_version(
            name="test_status",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )

        # Before materialization
        response = self.client.get(f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertFalse(response_data["is_materialized"])
        self.assertIn("materialization", response_data)
        self.assertTrue(response_data["materialization"]["can_materialize"])

        # After materialization
        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 43200,
            },
            format="json",
        )

        response = self.client.get(f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        # is_materialized is derived from saved_query.table_id — False until Temporal creates the table
        self.assertFalse(response_data["is_materialized"])
        self.assertIn("materialization", response_data)
        self.assertTrue(response_data["materialization"]["can_materialize"])
        self.assertIn("status", response_data["materialization"])
        self.assertIn("saved_query_id", response_data["materialization"])
        version = endpoint.get_version()
        assert version.saved_query is not None
        self.assertEqual(response_data["materialization"]["saved_query_id"], str(version.saved_query.id))
        self.assertEqual(response_data["current_version_id"], str(version.id))

    def test_materialization_status_endpoint(self):
        """Test the dedicated materialization_status endpoint returns only materialization data."""
        endpoint = create_endpoint_with_version(
            name="test_status_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )

        # Before materialization - should show can_materialize
        response = self.client.get(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/materialization_status/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertTrue(response_data["can_materialize"])
        self.assertNotIn("query", response_data)
        self.assertNotIn("created_by", response_data)

        # Enable materialization
        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 21600,
            },
            format="json",
        )

        # After materialization - should show full status
        response = self.client.get(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/materialization_status/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertTrue(response_data["can_materialize"])
        self.assertIn("status", response_data)
        self.assertIn("last_materialized_at", response_data)
        self.assertIn("error", response_data)
        # Verify no other endpoint fields are included
        self.assertNotIn("query", response_data)
        self.assertNotIn("created_by", response_data)
        self.assertNotIn("description", response_data)

    def test_cache_invalidated_after_query_update(self):
        """Test that updating endpoint query invalidates cache for materialized endpoints."""
        initial_query = {
            "kind": "HogQLQuery",
            "query": "SELECT 1 as value",
        }
        updated_query = {
            "kind": "HogQLQuery",
            "query": "SELECT 2 as value",
        }

        endpoint = create_endpoint_with_version(
            name="query_update_endpoint",
            team=self.team,
            query=initial_query,
            created_by=self.user,
            is_active=True,
        )
        version = endpoint.versions.first()

        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 86400,
            },
            format="json",
        )

        endpoint.refresh_from_db()
        version.refresh_from_db()
        self.assertEqual(endpoint.current_version, 1)
        saved_query = version.saved_query
        assert saved_query is not None
        saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        saved_query.last_run_at = timezone.now() - timedelta(minutes=20)
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="query_update_endpoint",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path",
        )
        saved_query.save()

        with mock.patch(
            "products.endpoints.backend.logic.execution.EndpointExecutionService._execute_query_and_respond"
        ) as mock_execute:
            old_cache_time = timezone.now() - timedelta(minutes=30)
            old_cached_response = Response(
                {
                    "results": [[1]],
                    "is_cached": True,
                    "last_refresh": old_cache_time,
                }
            )
            mock_execute.return_value = old_cached_response

            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {},
                format="json",
            )

            self.assertEqual(mock_execute.call_count, 2, "Old cache should be detected as stale and refreshed")

        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"query": updated_query},
            format="json",
        )

        endpoint.refresh_from_db()
        self.assertEqual(endpoint.current_version, 2, "Version should be incremented after query update")

        # Get the new version (version 2)
        new_version = endpoint.get_version()
        assert new_version is not None
        new_saved_query = new_version.saved_query
        assert new_saved_query is not None, "Materialization should be re-enabled after query update"
        new_saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        new_saved_query.last_run_at = timezone.now()
        new_saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="query_update_endpoint_v2",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path-v2",
        )
        new_saved_query.save()

        with mock.patch(
            "products.endpoints.backend.logic.execution.EndpointExecutionService._execute_query_and_respond"
        ) as mock_execute:
            new_cache_time = timezone.now() - timedelta(minutes=5)
            new_cached_response = Response(
                {
                    "results": [[1]],
                    "is_cached": True,
                    "last_refresh": new_cache_time,
                }
            )
            fresh_response = Response({"results": [[2]], "is_cached": False})

            mock_execute.side_effect = [new_cached_response, fresh_response]

            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {},
                format="json",
            )

            self.assertEqual(
                mock_execute.call_count,
                2,
                "Cache from before query update should be stale (older than new materialization)",
            )
            self.assertEqual(
                response.json()["results"], [[2]], "Should return fresh results after query update, not old cache"
            )

    def test_materialized_endpoint_rejects_filters_override(self):
        """Test that filters_override is rejected - use variables instead."""
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="materialized_filters_endpoint",
            query=self.sample_hogql_query,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="materialized_filters_endpoint",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path",
        )
        saved_query.save()
        endpoint = create_endpoint_with_version(
            name="materialized_filters_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        # Link saved_query to version
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save()

        # filters_override is no longer allowed - should be rejected
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
            {
                "filters_override": {
                    "properties": [{"type": "event", "key": "$lib", "operator": "exact", "value": "$web"}]
                }
            },
            format="json",
        )

        # Should fail with 400 since filters_override is not allowed for HogQL endpoints
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Not allowed for HogQL endpoints. Use variables instead.", response.json()["detail"])

    def test_stale_materialized_data_uses_inline_execution(self):
        """Test that stale materialized data triggers inline execution instead of using cached table."""
        # Create a materialized endpoint with a saved_query
        now = timezone.now()
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="stale_data_endpoint",
            query=self.sample_hogql_query,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=now - timedelta(hours=2),  # Last run 2 hours ago, freshness target 1 hour = stale
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="stale_data_endpoint",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path",
        )
        saved_query.save()

        endpoint = create_endpoint_with_version(
            name="stale_data_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
            data_freshness_seconds=3600,
        )
        # Link saved_query to version
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save()

        # Mock the execution methods to track which path is taken
        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_materialized_endpoint", return_value=Response({})
            ) as mock_materialized,
            mock.patch.object(
                EndpointExecutionService, "_execute_inline_endpoint", return_value=Response({})
            ) as mock_inline,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            # Should use inline execution because data is stale
            mock_inline.assert_called_once()
            mock_materialized.assert_not_called()

    @parameterized.expand(
        [
            ("eligible_query_serves_materialized", None, "materialized"),
            # Rules can tighten after a version is materialized; the table must stop being served then.
            # countDistinct over a range variable is one such query: a bucketed table cannot re-aggregate it.
            (
                "ineligible_query_serves_inline",
                {
                    "kind": "HogQLQuery",
                    "query": "SELECT countDistinct(person_id) FROM events "
                    "WHERE timestamp >= {variables.start_ts} AND timestamp < {variables.end_ts}",
                    "variables": {
                        "var-1": {"variableId": "var-1", "code_name": "start_ts", "value": "2024-01-01"},
                        "var-2": {"variableId": "var-2", "code_name": "end_ts", "value": "2024-02-01"},
                    },
                },
                "inline",
            ),
        ]
    )
    def test_fresh_materialized_data_uses_materialized_table(
        self, _name: str, ineligible_query: dict[str, Any] | None, expected_path: str
    ) -> None:
        """Test that fresh materialized data uses the materialized table for faster execution."""
        query = ineligible_query if ineligible_query is not None else self.sample_hogql_query
        # Create a materialized endpoint with fresh data
        now = timezone.now()
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="fresh_data_endpoint",
            query=self.sample_hogql_query,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=now - timedelta(minutes=30),  # Last run 30 min ago, sync every 1 hour = fresh
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="fresh_data_endpoint",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path",
        )
        saved_query.save()

        endpoint = create_endpoint_with_version(
            name="fresh_data_endpoint",
            team=self.team,
            query=query,
            created_by=self.user,
            is_active=True,
        )
        # Link saved_query to version
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save()

        # Mock the execution methods to track which path is taken
        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_materialized_endpoint", return_value=Response({})
            ) as mock_materialized,
            mock.patch.object(
                EndpointExecutionService, "_execute_inline_endpoint", return_value=Response({})
            ) as mock_inline,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(mock_materialized.call_count, int(expected_path == "materialized"))
            self.assertEqual(mock_inline.call_count, int(expected_path == "inline"))

    @parameterized.expand(
        [
            ("stale_serves_inline", timedelta(hours=2), "inline"),
            ("fresh_serves_materialized", timedelta(minutes=10), "materialized"),
        ]
    )
    def test_v2_migrated_staleness_keys_on_data_freshness(self, _name, materialized_age, expected_path):
        """The serve-time staleness guard must key on the version's data_freshness_seconds,
        or stale data is served forever."""
        now = timezone.now()
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="v2_staleness_endpoint",
            query=self.sample_hogql_query,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=now - materialized_age,
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="v2_staleness_endpoint",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path",
        )
        saved_query.save()

        endpoint = create_endpoint_with_version(
            name="v2_staleness_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
            data_freshness_seconds=3600,
        )
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save()

        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_materialized_endpoint", return_value=Response({})
            ) as mock_materialized,
            mock.patch.object(
                EndpointExecutionService, "_execute_inline_endpoint", return_value=Response({})
            ) as mock_inline,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        if expected_path == "inline":
            mock_inline.assert_called_once()
            mock_materialized.assert_not_called()
        else:
            mock_materialized.assert_called_once()
            mock_inline.assert_not_called()

    def test_materialization_status_derives_last_materialized_at_from_jobs(self):
        """v2 DAG runs record success on DataModelingJob without touching saved_query.last_run_at;
        the status payload must report the real materialization time, not the frozen v1 field."""
        job_time = timezone.now() - timedelta(days=2)
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="status_freshness_endpoint",
            query=self.sample_hogql_query,
            is_materialized=True,
            status=None,
            last_run_at=timezone.now() - timedelta(days=3),
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="status_freshness_endpoint",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/status-freshness",
        )
        saved_query.save(update_fields=["table"])
        endpoint = create_endpoint_with_version(
            name="status_freshness_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save()
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.COMPLETED,
            engine=DataModelingJob.Engine.CLICKHOUSE,
            last_run_at=job_time,
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/materialization_status/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["last_materialized_at"], job_time.isoformat())
        self.assertEqual(response.json()["status"], DataModelingJob.Status.COMPLETED)
        self.assertTrue(response.json()["enabled"])
        self.assertFalse(response.json()["ready"])

    @parameterized.expand(
        [
            (DataModelingJob.Status.RUNNING, None),
            (DataModelingJob.Status.FAILED, "refresh failed"),
        ]
    )
    def test_materialization_status_reports_latest_attempt_and_retains_fresh_build(self, job_status, error):
        completed_at = timezone.now() - timedelta(minutes=5)
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=f"status-{job_status.lower()}",
            query=self.sample_hogql_query,
            is_materialized=True,
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name=f"status_{job_status.lower()}",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern=f"s3://test-bucket/{job_status.lower()}",
        )
        saved_query.save(update_fields=["table"])
        endpoint = create_endpoint_with_version(
            name=f"status-{job_status.lower()}",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            data_freshness_seconds=3600,
        )
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save(update_fields=["saved_query"])
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.COMPLETED,
            engine=DataModelingJob.Engine.CLICKHOUSE,
            last_run_at=completed_at,
        )
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=job_status,
            engine=DataModelingJob.Engine.CLICKHOUSE,
            error=error,
            last_run_at=timezone.now(),
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/materialization_status/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["status"], job_status)
        self.assertEqual(response.json()["error"], error or "")
        self.assertEqual(response.json()["last_materialized_at"], completed_at.isoformat())
        self.assertTrue(response.json()["ready"])

    def test_force_mode_uses_materialized_table(self):
        """Test that 'force' mode on a materialized endpoint still uses the materialized table (not inline)."""
        now = timezone.now()
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="force_mode_endpoint",
            query=self.sample_hogql_query,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=now - timedelta(minutes=30),
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="force_mode_endpoint",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path",
        )
        saved_query.save()

        endpoint = create_endpoint_with_version(
            name="force_mode_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        # Link saved_query to version
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save()

        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_materialized_endpoint", return_value=Response({})
            ) as mock_materialized,
            mock.patch.object(
                EndpointExecutionService, "_execute_inline_endpoint", return_value=Response({})
            ) as mock_inline,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"refresh": "force"},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            # 'force' should still use materialized table, just bypass cache
            mock_materialized.assert_called_once()
            mock_inline.assert_not_called()

    def test_direct_mode_bypasses_materialization(self):
        """Test that 'direct' mode on a materialized endpoint bypasses materialization and runs inline."""
        now = timezone.now()
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="direct_mode_endpoint",
            query=self.sample_hogql_query,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=now - timedelta(minutes=30),
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="direct_mode_endpoint",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path",
        )
        saved_query.save()

        endpoint = create_endpoint_with_version(
            name="direct_mode_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        # Link saved_query to version
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save()

        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_materialized_endpoint", return_value=Response({})
            ) as mock_materialized,
            mock.patch.object(
                EndpointExecutionService, "_execute_inline_endpoint", return_value=Response({})
            ) as mock_inline,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"refresh": "direct"},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            # 'direct' should bypass materialization and run inline
            mock_inline.assert_called_once()
            mock_materialized.assert_not_called()

    def test_direct_mode_rejected_for_non_materialized_endpoint(self):
        """Test that 'direct' mode is rejected for non-materialized endpoints."""
        endpoint = create_endpoint_with_version(
            name="non_materialized_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
            {"refresh": "direct"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("direct", response.json()["detail"].lower())
        self.assertIn("materialized", response.json()["detail"].lower())

    def test_materialized_insight_endpoint_with_breakdown_executes_correctly(self):
        """Test that insight-based endpoints (TrendsQuery) with breakdowns work when materialized.

        This verifies that:
        1. TrendsQuery is converted to HogQL when materialized
        2. The saved_query.query contains HogQL, not the original TrendsQuery
        3. Execution uses saved_query.query (HogQL) instead of version.query (TrendsQuery)
        """
        trends_query_with_breakdown = {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview", "math": "total"}],
            "dateRange": {"date_from": "-7d"},
            "interval": "day",
            "breakdownFilter": {
                "breakdown": "$browser",
                "breakdown_type": "event",
                "breakdown_limit": 5,
            },
        }

        # Create events so the query runner can generate valid HogQL
        _create_event(team=self.team, event="$pageview", distinct_id="user1")
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name="trends_breakdown_materialized",
            team=self.team,
            query=trends_query_with_breakdown,
            created_by=self.user,
            is_active=True,
        )

        # Enable materialization
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 43200,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        # Verify the saved_query contains HogQL (not TrendsQuery)
        version = endpoint.versions.first()
        version.refresh_from_db()
        self.assertIsNotNone(version.saved_query)
        saved_query = version.saved_query
        assert saved_query is not None

        # The saved_query.query should be HogQL, not TrendsQuery
        self.assertEqual(saved_query.query["kind"], "HogQLQuery")
        self.assertIn("query", saved_query.query)
        # The HogQL should contain the breakdown column
        hogql_str = saved_query.query["query"].lower()
        self.assertIn("select", hogql_str)
        self.assertIn("from", hogql_str)

        # The version.query should still be the original TrendsQuery
        self.assertEqual(version.query["kind"], "TrendsQuery")

        # Set up the saved_query as completed with a table
        saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        saved_query.last_run_at = timezone.now()
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="trends_breakdown_materialized",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/trends-breakdown",
        )
        saved_query.save()

        # Execute the endpoint and verify it uses the materialized path correctly
        # Must provide the breakdown variable (required for security - prevents data leakage)
        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"variables": {"$browser": "Chrome"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            # Verify the query was executed
            mock_exec.assert_called()
            # The query should be HogQL selecting from the materialized table
            query_request_data = mock_exec.call_args[0][0]
            query_payload = query_request_data["query"]
            self.assertEqual(query_payload["kind"], "HogQLQuery")
            query_sql = query_payload["query"].lower()
            # Should select from the materialized table name
            self.assertIn("trends_breakdown_materialized", query_sql)
            # A single `breakdown` stores breakdown_value as a scalar, so the filter is an equality
            self.assertIn("equals(breakdown_value, 'chrome')", query_sql)
            self.assertIn("chrome", query_sql)

    @parameterized.expand(
        [
            ("single_breakdown", {"breakdown": "$browser", "breakdown_type": "event"}, {"$browser": "Chrome"}),
            ("breakdowns_one", {"breakdowns": [{"property": "$browser", "type": "event"}]}, {"$browser": "Chrome"}),
            (
                "breakdowns_two",
                {"breakdowns": [{"property": "$browser", "type": "event"}, {"property": "$os", "type": "event"}]},
                {"$browser": "Chrome", "$os": "Mac OS X"},
            ),
        ]
    )
    def test_materialized_breakdown_filter_matches_stored_column_type(
        self, _name: str, breakdown_filter: dict[str, Any], variables: dict[str, str]
    ) -> None:
        for distinct_id, browser, os in [("u1", "Chrome", "Mac OS X"), ("u2", "Firefox", "Windows")]:
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=distinct_id,
                properties={"$browser": browser, "$os": os},
            )
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name=f"breakdown_filter_{_name}",
            team=self.team,
            query=self._trends_query(breakdownFilter=breakdown_filter),
            created_by=self.user,
            is_active=True,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 43200},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        saved_query = endpoint.versions.get().saved_query
        assert saved_query is not None
        saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        saved_query.last_run_at = timezone.now()
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name=saved_query.name,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/breakdown-filter",
        )
        saved_query.save()

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"variables": variables},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        materialized_sql = mock_exec.call_args[0][0]["query"]["query"]

        # Swap the table for the HogQL it materializes, so the filter meets the real breakdown_value type.
        self.assertIn(f"FROM {saved_query.name} ", materialized_sql)
        result = execute_hogql_query(
            materialized_sql.replace(f"FROM {saved_query.name} ", f"FROM ({saved_query.query['query']}) "),
            team=self.team,
        )

        assert result.columns is not None
        breakdown_index = result.columns.index("breakdown_value")
        breakdown_values = [row[breakdown_index] for row in result.results]
        expected = list(variables.values())
        self.assertEqual(
            breakdown_values,
            [expected[0] if "breakdown" in breakdown_filter else expected],
        )

    def test_materialized_insight_filters_override_without_value_does_not_bypass_required_breakdown(self):
        # SECURITY: a filters_override whose property carries no usable value adds no WHERE clause
        # in apply_materialized_filters, so it must not be allowed to skip the required-breakdown
        # check — otherwise the caller gets every materialized breakdown row.
        trends_query_with_breakdown = {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview", "math": "total"}],
            "dateRange": {"date_from": "-7d"},
            "interval": "day",
            "breakdownFilter": {"breakdown": "$browser", "breakdown_type": "event", "breakdown_limit": 5},
        }
        _create_event(team=self.team, event="$pageview", distinct_id="user1")
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name="trends_breakdown_secure",
            team=self.team,
            query=trends_query_with_breakdown,
            created_by=self.user,
            is_active=True,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 43200},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        version = endpoint.versions.first()
        version.refresh_from_db()
        saved_query = version.saved_query
        assert saved_query is not None
        saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        saved_query.last_run_at = timezone.now()
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="trends_breakdown_secure",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/trends-breakdown-secure",
        )
        saved_query.save()

        # Property with a key but no value: passes the deprecated-override gate yet yields no filter.
        with mock.patch.object(EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"filters_override": {"properties": [{"key": "$browser", "type": "event"}]}},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("Required variable", str(response.json()))

        # A filters_override that DOES carry a usable value still satisfies the requirement.
        with mock.patch.object(EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"filters_override": {"properties": [{"key": "$browser", "type": "event", "value": "Chrome"}]}},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

    def test_materialized_multi_breakdown_filters_override_does_not_bypass_required_breakdowns(self):
        # SECURITY: filters_override applies only its first property as a single breakdown filter, so
        # it can never satisfy a multi-breakdown endpoint — supplying one value must not let the caller
        # omit the other required breakdown variables (which would leak rows across them).
        trends_multi_breakdown = {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview", "math": "total"}],
            "dateRange": {"date_from": "-7d"},
            "interval": "day",
            "breakdownFilter": {
                "breakdowns": [
                    {"property": "$browser", "type": "event"},
                    {"property": "$os", "type": "event"},
                ],
                "breakdown_limit": 5,
            },
        }
        _create_event(team=self.team, event="$pageview", distinct_id="user1")
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name="trends_multi_breakdown_secure",
            team=self.team,
            query=trends_multi_breakdown,
            created_by=self.user,
            is_active=True,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 43200},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        version = endpoint.versions.first()
        version.refresh_from_db()
        saved_query = version.saved_query
        assert saved_query is not None
        saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        saved_query.last_run_at = timezone.now()
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="trends_multi_breakdown_secure",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/trends-multi-breakdown-secure",
        )
        saved_query.save()

        # Supplying only one breakdown value via filters_override leaves $os unfiltered.
        with mock.patch.object(EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"filters_override": {"properties": [{"key": "$browser", "type": "event", "value": "Chrome"}]}},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("Required variable", str(response.json()))

    def test_materialized_multi_breakdown_one_optional_filters_override_does_not_bypass_required(self):
        # SECURITY: with one of two breakdowns optional, exactly one REQUIRED variable remains — but
        # filters_override still applies a single positionless filter, so it must not satisfy the
        # required check on a multi-breakdown endpoint (the required dimension would go unconstrained).
        endpoint = self._create_materialized_trends_endpoint(
            name="trends_multi_optional_fo",
            breakdowns=[
                {"property": "$os", "type": "event"},
                {"property": "$browser", "type": "event"},
            ],
            optional=["$browser"],
        )

        with mock.patch.object(EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"filters_override": {"properties": [{"key": "$os", "type": "event", "value": "Mac OS X"}]}},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("Required variable", str(response.json()))

    def test_materialized_hogql_endpoint_with_variable_executes_correctly(self):
        """Test that HogQL endpoints with variables work when materialized.

        Flow:
        1. Create endpoint: SELECT count(), toDate(timestamp) FROM events WHERE event = {variables.event_name} GROUP BY toDate(timestamp)
        2. Materialize: Query transformed to include event column, remove WHERE
        3. Execute with variable: Should filter by event column in materialized table
        """
        hogql_query_with_variable = {
            "kind": "HogQLQuery",
            "query": "SELECT count(), toDate(timestamp) FROM events WHERE event = {variables.event_name} GROUP BY toDate(timestamp)",
            "variables": {
                "var-event-123": {
                    "variableId": "var-event-123",
                    "code_name": "event_name",
                    "value": "$pageview",
                }
            },
        }

        # Create events so the query is valid
        _create_event(team=self.team, event="$pageview", distinct_id="user1")
        _create_event(team=self.team, event="$click", distinct_id="user1")
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name="hogql_variable_materialized",
            team=self.team,
            query=hogql_query_with_variable,
            created_by=self.user,
            is_active=True,
        )

        # Enable materialization
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {
                "is_materialized": True,
                "data_freshness_seconds": 43200,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        # Verify the saved_query was created and transformed
        version = endpoint.versions.first()
        version.refresh_from_db()
        self.assertIsNotNone(version.saved_query)
        saved_query = version.saved_query
        assert saved_query is not None

        # The saved_query.query should be transformed HogQL:
        # - event_name column added to SELECT
        # - WHERE clause removed (or simplified)
        # - GROUP BY includes event_name
        self.assertEqual(saved_query.query["kind"], "HogQLQuery")
        transformed_sql = saved_query.query["query"].lower()
        # Should have event_name in the query (added as column)
        self.assertIn("event_name", transformed_sql)
        # Should NOT have the variable placeholder anymore
        self.assertNotIn("{variables", transformed_sql)

        # Set up the saved_query as completed with a table
        saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        saved_query.last_run_at = timezone.now()
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name="hogql_variable_materialized",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/hogql-variable",
        )
        saved_query.save()

        # Execute with variable filter
        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"variables": {"event_name": "$pageview"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            mock_exec.assert_called()

            # Verify the query has the variable filter applied
            query_request_data = mock_exec.call_args[0][0]
            query_payload = query_request_data["query"]
            self.assertEqual(query_payload["kind"], "HogQLQuery")
            query_sql = query_payload["query"].lower()

            # Should select from the materialized table
            self.assertIn("hogql_variable_materialized", query_sql)
            # Should have WHERE clause with event_name filter
            self.assertIn("where", query_sql)
            self.assertIn("event_name", query_sql)
            self.assertIn("$pageview", query_sql)

    @parameterized.expand(
        [
            ("completed_hides_stale_error", DataWarehouseSavedQuery.Status.COMPLETED, "Previous error", ""),
            ("failed_shows_error", DataWarehouseSavedQuery.Status.FAILED, "Query failed", "Query failed"),
            ("running_shows_error", DataWarehouseSavedQuery.Status.RUNNING, "Previous error", "Previous error"),
            ("completed_no_error", DataWarehouseSavedQuery.Status.COMPLETED, None, ""),
        ],
    )
    def test_materialization_error_visibility_by_status(self, _name, sq_status, latest_error, expected_error):
        endpoint = create_endpoint_with_version(
            name=f"test_error_visibility_{_name}",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )
        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )
        version = endpoint.versions.first()
        version.refresh_from_db()
        saved_query = version.saved_query
        saved_query.status = sq_status
        saved_query.latest_error = latest_error
        saved_query.save()

        response = self.client.get(f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["materialization"]["error"], expected_error)

    def test_enable_materialization_creates_dag_node(self):
        endpoint = create_endpoint_with_version(
            name="dag_node_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        from products.data_modeling.backend.facade.models import Node

        version = endpoint.versions.first()
        version.refresh_from_db()
        assert version.saved_query is not None

        node = Node.objects.filter(team=self.team, saved_query=version.saved_query).first()
        assert node is not None

        node_response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/{node.id}/")
        self.assertEqual(node_response.status_code, status.HTTP_200_OK, node_response.json())
        self.assertEqual(node_response.json()["endpoint"], {"name": endpoint.name, "version": version.version})

    def test_disable_materialization_removes_dag_node(self):
        endpoint = create_endpoint_with_version(
            name="remove_dag_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )

        version = endpoint.versions.first()
        version.refresh_from_db()
        assert version.saved_query is not None
        saved_query_id = version.saved_query.id

        from products.data_modeling.backend.facade.models import Node

        self.assertTrue(Node.objects.filter(team=self.team, saved_query_id=saved_query_id).exists())

        with (
            mock.patch.object(DataWarehouseSavedQuery, "revert_materialization", side_effect=RuntimeError("boom")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            failed_response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": False},
                format="json",
            )

        self.assertEqual(failed_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(DataWarehouseSavedQuery.objects.get(id=saved_query_id).deleted)
        self.assertTrue(Node.objects.filter(team=self.team, saved_query_id=saved_query_id).exists())

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": False},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertFalse(Node.objects.filter(team=self.team, saved_query_id=saved_query_id).exists())

    def test_delete_endpoint_removes_dag_node(self):
        endpoint = create_endpoint_with_version(
            name="delete_dag_endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )

        version = endpoint.versions.first()
        version.refresh_from_db()
        assert version.saved_query is not None
        saved_query_id = version.saved_query.id

        from products.data_modeling.backend.facade.models import Node

        self.assertTrue(Node.objects.filter(team=self.team, saved_query_id=saved_query_id).exists())

        response = self.client.delete(f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/")

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Node.objects.filter(team=self.team, saved_query_id=saved_query_id).exists())

    def test_materialization_replaces_breakdown_sentinels_in_hogql(self):
        from posthog.hogql_queries.utils.breakdowns import BREAKDOWN_NULL_STRING_LABEL, BREAKDOWN_OTHER_STRING_LABEL

        trends_query = {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview", "math": "total"}],
            "dateRange": {"date_from": "-7d"},
            "breakdownFilter": {
                "breakdown": "$browser",
                "breakdown_type": "event",
                "breakdown_limit": 5,
            },
        }

        _create_event(team=self.team, event="$pageview", distinct_id="user1")
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name="sentinel_mat_test",
            team=self.team,
            query=trends_query,
            created_by=self.user,
            is_active=True,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        version = endpoint.versions.first()
        version.refresh_from_db()
        saved_query = version.saved_query
        assert saved_query is not None

        hogql_text = saved_query.query.get("query", "")
        self.assertNotIn(BREAKDOWN_NULL_STRING_LABEL, hogql_text)
        self.assertNotIn(BREAKDOWN_OTHER_STRING_LABEL, hogql_text)

    def test_materialization_failure_after_query_change_returns_success_with_error(self):
        from products.warehouse_sources.backend.facade.models import DataWarehouseTable

        initial_query = {"kind": "HogQLQuery", "query": "SELECT * FROM events LIMIT 10"}
        endpoint = create_endpoint_with_version(
            name="mat_fail_test",
            team=self.team,
            query=initial_query,
            created_by=self.user,
            is_active=True,
        )
        version = endpoint.versions.first()

        # Set up materialization on v1
        saved_query = DataWarehouseSavedQuery.objects.create(
            name=f"{endpoint.name}_v1",
            team=self.team,
            query=initial_query,
            is_materialized=True,
            origin=DataWarehouseSavedQuery.Origin.ENDPOINT,
        )
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name=f"{endpoint.name}_v1_table",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern=f"s3://test-bucket/{endpoint.name}_v1_table",
        )
        saved_query.table = table
        saved_query.save()
        version.saved_query = saved_query
        version.save()

        # Update with a new query — version creation succeeds, but materialization fails
        new_query = {"kind": "HogQLQuery", "query": "SELECT * FROM events WHERE timestamp > now() - INTERVAL 1 DAY"}
        with mock.patch.object(
            EndpointMaterializationService,
            "_enable_materialization_inner",
            side_effect=Exception("Temporal unavailable"),
        ):
            response = self.client.put(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"query": new_query},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        # New version was created despite materialization failure
        endpoint.refresh_from_db()
        self.assertEqual(endpoint.current_version, 2)

        # Response includes materialization error
        self.assertIn("materialization_error", response.json())
        self.assertIn("Failed to enable materialization", response.json()["materialization_error"])

    def test_materialization_failure_without_query_change_still_raises(self):
        endpoint = create_endpoint_with_version(
            name="mat_fail_no_version",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        with mock.patch.object(
            EndpointMaterializationService,
            "_enable_materialization_inner",
            side_effect=Exception("Temporal unavailable"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, "data_freshness_seconds": 86400},
                format="json",
            )

        # Unexpected internal failures surface as a server error, not a request error
        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)

    def test_materialized_relative_date_range_advances_on_refresh(self):
        _create_event(team=self.team, event="$pageview", distinct_id="u1")
        flush_persons_and_events()

        trends_query = self._trends_query(
            series=[{"kind": "EventsNode", "event": "$pageview", "math": "total"}],
            dateRange={"date_from": "-30d"},
            interval="day",
        )

        with time_machine.travel("2026-04-20T12:00:00Z", tick=False):
            endpoint = create_endpoint_with_version(
                name="relative_dates_stay_fresh",
                team=self.team,
                query=trends_query,
                created_by=self.user,
                is_active=True,
            )

            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, "data_freshness_seconds": 86400},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

            version = endpoint.versions.first()
            version.refresh_from_db()
            saved_query = version.saved_query
            assert saved_query is not None
            self.assertIn("2026-04-20", saved_query.query["query"])

        with time_machine.travel("2026-04-30T12:00:00Z", tick=False):
            prepare_executable_query(saved_query)

            saved_query.refresh_from_db()
            hogql = saved_query.query["query"]
            self.assertIn("2026-04-30", hogql)
            self.assertNotIn("2026-04-20", hogql)

    def test_prepare_executable_query_raises_when_no_linked_version(self):
        saved_query = DataWarehouseSavedQuery.objects.create(
            name="orphan_saved_query",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
        )

        with self.assertRaises(OrphanedEndpointSavedQueryError):
            prepare_executable_query(saved_query)

    @parameterized.expand(
        [
            ("multi_arg_concat_equality", "properties.label = concat('x-', {variables.item})"),
            ("like_concat", "properties.$current_url LIKE concat('%', {variables.item}, '%')"),
            ("multi_arg_range_wrapper", "timestamp >= toDateTime64({variables.item}, 6, 'UTC')"),
        ]
    )
    def test_prepare_executable_query_turns_off_version_that_no_longer_materializes(self, _name: str, predicate: str):
        saved_query, version = self._unmaterializable_endpoint_version(_name, predicate)
        previously_built = saved_query.query

        with self.assertRaises(MaterializationNotSupportedError) as raised:
            prepare_executable_query(saved_query)

        self.assertIn("turned off", str(raised.exception))
        saved_query.refresh_from_db()
        self.assertEqual(saved_query.query, previously_built)
        self.assertTrue(saved_query.deleted)
        version.refresh_from_db()
        self.assertIsNone(version.saved_query)
        log = ActivityLog.objects.get(
            team_id=self.team.pk, scope="EndpointVersion", activity="materialization_disabled"
        )
        self.assertIsNone(log.user)
        assert log.detail is not None
        self.assertIn("compared directly", log.detail["context"]["reason"])

    def test_prepare_executable_query_keeps_version_another_endpoint_reads(self):
        saved_query, version = self._unmaterializable_endpoint_version(
            "read_by_other", "properties.label = concat('x-', {variables.item})"
        )
        reader = Endpoint.objects.create(name="reader", team=self.team, created_by=self.user)
        EndpointVersion.objects.create(
            endpoint=reader,
            version=1,
            query={"kind": "HogQLQuery", "query": f"SELECT * FROM {saved_query.name}"},
            created_by=self.user,
        )

        with self.assertRaises(MaterializationNotSupportedError) as raised:
            prepare_executable_query(saved_query)

        self.assertNotIn("turned off", str(raised.exception))
        saved_query.refresh_from_db()
        self.assertFalse(saved_query.deleted)
        version.refresh_from_db()
        self.assertEqual(version.saved_query, saved_query)

    def _unmaterializable_endpoint_version(
        self, _name: str, predicate: str
    ) -> tuple[DataWarehouseSavedQuery, EndpointVersion]:
        version_query = {
            "kind": "HogQLQuery",
            "query": f"SELECT count() AS c FROM events WHERE event = '$pageview' AND {predicate}",
            "variables": {"var-1": {"variableId": "var-1", "code_name": "item", "value": "1"}},
        }
        endpoint = create_endpoint_with_version(
            name=f"legacy_{_name}",
            team=self.team,
            query=version_query,
            created_by=self.user,
            is_active=True,
        )
        previously_built = {"kind": "HogQLQuery", "query": "SELECT count() AS c, properties.label AS item FROM events"}
        saved_query = DataWarehouseSavedQuery.objects.create(
            name=f"legacy_{_name}_v1",
            team=self.team,
            query=previously_built,
            created_by=self.user,
            origin=DataWarehouseSavedQuery.Origin.ENDPOINT,
        )
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save(update_fields=["saved_query"])
        return saved_query, version

    def test_enable_materialization_links_version_before_immediate_run(self):
        endpoint = create_endpoint_with_version(
            name="hundred",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        observed: dict = {}

        def simulate_immediate_temporal_run(self_saved_query, **kwargs):
            # schedule_materialization() triggers an immediate run on a separate worker
            # process, which sees only committed DB state. Capture whether the version is
            # already linked, then run the real activity code that throws when it isn't.
            observed["link_committed"] = EndpointVersion.objects.filter(saved_query_id=self_saved_query.id).exists()
            prepare_executable_query(self_saved_query)

        with mock.patch.object(
            DataWarehouseSavedQuery,
            "schedule_materialization",
            autospec=True,
            side_effect=simulate_immediate_temporal_run,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, "data_freshness_seconds": 86400},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertTrue(
            observed.get("link_committed"),
            "EndpointVersion must be linked to the saved query before materialization is scheduled",
        )

    def test_enable_materialization_syncs_dag_node_before_scheduling(self):
        # the v2 detection and freshness write-through in schedule_materialization resolve the
        # saved query through its Node row — scheduling before the node exists silently routes
        # new endpoints on v2 teams back onto v1 schedules
        endpoint = create_endpoint_with_version(
            name="node-first",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        observed: dict = {}

        def capture_node_state(self_saved_query, **kwargs):
            observed["node_exists"] = Node.objects.filter(saved_query_id=self_saved_query.id).exists()

        with mock.patch.object(
            DataWarehouseSavedQuery,
            "schedule_materialization",
            autospec=True,
            side_effect=capture_node_state,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, "data_freshness_seconds": 86400},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertTrue(
            observed.get("node_exists"),
            "The DAG node must exist before materialization is scheduled",
        )

    def test_immediate_run_only_on_newly_enabled_materialization(self):
        endpoint = create_endpoint_with_version(
            name="v2-initial-run",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        mock_client = mock.AsyncMock()
        with (
            mock.patch(
                "products.data_modeling.backend.schedule.get_v2_saved_query_ids",
                side_effect=lambda ids, **_kwargs: set(ids),
            ),
            mock.patch(
                "products.data_modeling.backend.logic.node_materialization.sync_connect",
                return_value=mock_client,
            ),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                    {"is_materialized": True, "data_freshness_seconds": 86400},
                    format="json",
                )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            mock_client.start_workflow.assert_called_once()
            self.assertEqual(mock_client.start_workflow.call_args[0][0], "data-modeling-materialize-view")

            mock_client.start_workflow.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                    {"description": "metadata only"},
                    format="json",
                )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            # a retained enable must not restart materialization: only a newly created
            # saved query (first enable, re-enable, version bump) gets the initial run
            mock_client.start_workflow.assert_not_called()

    def test_unsatisfiable_freshness_returns_400(self):
        endpoint = create_endpoint_with_version(
            name="too-fresh",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        with mock.patch.object(
            DataWarehouseSavedQuery,
            "schedule_materialization",
            autospec=True,
            side_effect=UnsatisfiableFrequencyError("target 0:15:00 is fresher than its sources deliver (6:00:00)"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, "data_freshness_seconds": 900},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("fresher than", response.json()["detail"])

    def _create_materialized_trends_endpoint(self, name: str, breakdowns: list[dict], optional: list[str]):
        """Shared helper for the optional-breakdown tests. Stands up a materialized TrendsQuery
        endpoint whose saved_query is in COMPLETED status with a backing DataWarehouseTable —
        the same minimal setup `test_materialized_insight_endpoint_with_breakdown_executes_correctly`
        uses to drive the materialized read path."""
        trends_query = {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview", "math": "total"}],
            "dateRange": {"date_from": "-7d"},
            "interval": "day",
            "breakdownFilter": {"breakdowns": breakdowns, "breakdown_limit": 5},
        }

        _create_event(team=self.team, event="$pageview", distinct_id="user1")
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name=name,
            team=self.team,
            query=trends_query,
            created_by=self.user,
            is_active=True,
        )
        # Persist the optional list on the live version.
        version = endpoint.versions.first()
        version.optional_breakdown_properties = optional
        version.save(update_fields=["optional_breakdown_properties"])

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 43200},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        version.refresh_from_db()
        saved_query = version.saved_query
        assert saved_query is not None
        saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        saved_query.last_run_at = timezone.now()
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name=name,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern=f"s3://test-bucket/{name}",
        )
        saved_query.save()
        return endpoint

    def test_optional_breakdown_materialized_allows_missing_variable(self):
        """Materialized endpoint with $browser marked optional should accept /run with no variables — and
        the resulting HogQL should NOT include a $browser WHERE filter (aggregate across all values)."""
        endpoint = self._create_materialized_trends_endpoint(
            name="trends_browser_optional",
            breakdowns=[{"property": "$browser", "type": "event"}],
            optional=["$browser"],
        )

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        mock_exec.assert_called()
        query_payload = mock_exec.call_args[0][0]["query"]
        self.assertEqual(query_payload["kind"], "HogQLQuery")
        # No breakdown_value WHERE filter when the dimension is optional and absent.
        self.assertNotIn("has(breakdown_value", query_payload["query"].lower())

    def test_optional_breakdown_materialized_still_allows_explicit_value(self):
        """Even though $browser is optional, callers can still pass it and get a filtered result."""
        endpoint = self._create_materialized_trends_endpoint(
            name="trends_browser_opt_explicit",
            breakdowns=[{"property": "$browser", "type": "event"}],
            optional=["$browser"],
        )

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"variables": {"$browser": "Chrome"}},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        mock_exec.assert_called()
        query_sql = mock_exec.call_args[0][0]["query"]["query"].lower()
        self.assertIn("has(breakdown_value", query_sql)
        self.assertIn("chrome", query_sql)

    def test_required_breakdown_still_400s_when_missing(self):
        """Without the flag, behavior is unchanged — missing breakdown var on a materialized endpoint
        is still rejected. This is the regression check on the security wall."""
        endpoint = self._create_materialized_trends_endpoint(
            name="trends_browser_required",
            breakdowns=[{"property": "$browser", "type": "event"}],
            optional=[],
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("$browser", response.json().get("detail", ""))

    def test_multi_breakdown_one_required_one_optional_only_required_provided(self):
        """The headline path: 2 breakdowns, $os required and $browser optional. Caller passes only
        $os. Expect 200, $os filter applied, no $browser filter — aggregate across all browsers."""
        endpoint = self._create_materialized_trends_endpoint(
            name="trends_multi_one_optional",
            breakdowns=[
                {"property": "$os", "type": "event"},
                {"property": "$browser", "type": "event"},
            ],
            optional=["$browser"],
        )

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
                {"variables": {"$os": "Mac OS X"}},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        mock_exec.assert_called()
        query_sql = mock_exec.call_args[0][0]["query"]["query"].lower()
        # The $os filter lands on breakdown_value[N]; the $browser filter does NOT appear at all
        # — there's only one positional breakdown_value index referenced.
        self.assertEqual(query_sql.count("breakdown_value["), 1)
        self.assertIn("mac os x", query_sql)

    def test_multi_breakdown_one_required_one_optional_missing_required_rejected(self):
        """Inverse of the above: optional $browser is fine, but missing required $os 400s."""
        endpoint = self._create_materialized_trends_endpoint(
            name="trends_multi_missing_required",
            breakdowns=[
                {"property": "$os", "type": "event"},
                {"property": "$browser", "type": "event"},
            ],
            optional=["$browser"],
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run",
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        # Required missing list should mention $os, not $browser.
        detail = response.json().get("detail", "")
        self.assertIn("$os", detail)
        self.assertNotIn("$browser", detail)

    def test_build_endpoint_hogql_performs_no_db_writes(self):
        _create_event(team=self.team, event="$pageview", distinct_id="u1")
        flush_persons_and_events()

        insight_query = {
            "kind": "TrendsQuery",
            "series": [{"kind": "EventsNode", "event": "$pageview", "math": "total"}],
            "dateRange": {"date_from": "-7d"},
        }

        # The HogQL database build reads team.revenue_analytics_config, which creates the row on a team's
        # first access. Create it first so the capture measures only build_endpoint_hogql.
        get_or_create_team_extension(self.team, TeamRevenueAnalyticsConfig)

        with CaptureQueriesContext(connection) as ctx:
            build_endpoint_hogql(insight_query, self.team)

        write_prefixes = ("insert", "update", "delete")
        writes = [q["sql"] for q in ctx.captured_queries if q["sql"].lstrip().lower().startswith(write_prefixes)]
        self.assertEqual(writes, [], f"build_endpoint_hogql wrote to Postgres: {writes}")

    def test_deactivating_one_version_keeps_current_version_materialization(self):
        """PATCH ?version=N {is_active: false} must not touch the current version's materialization."""
        endpoint = create_endpoint_with_version(
            name="version-deactivate-endpoint",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        # Create v2 by changing the query
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"query": {"kind": "HogQLQuery", "query": "SELECT event FROM events LIMIT 5"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        # Materialize v2 (the current version)
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        v2 = endpoint.get_version(2)
        self.assertIsNotNone(v2.saved_query)

        # Deactivate v1 only
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_active": False, "version": 1},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        v1 = endpoint.get_version(1)
        self.assertFalse(v1.is_active)
        endpoint.refresh_from_db()
        self.assertTrue(endpoint.is_active)

        # v2's materialization must be untouched
        v2.refresh_from_db()
        self.assertIsNotNone(v2.saved_query_id, "current version's materialization was disabled by mistake")
        assert v2.saved_query is not None
        self.assertFalse(v2.saved_query.deleted)

    def test_deactivating_materialized_version_disables_its_materialization(self):
        """PATCH ?version=N {is_active: false} on a materialized version tears down its own schedule."""
        endpoint = create_endpoint_with_version(
            name="version-deactivate-materialized",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        v1 = endpoint.get_version(1)
        self.assertIsNotNone(v1.saved_query_id)
        saved_query_id = v1.saved_query_id

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_active": False, "version": 1},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        v1.refresh_from_db()
        self.assertFalse(v1.is_active)
        self.assertIsNone(v1.saved_query_id, "deactivated version kept its materialization")
        self.assertTrue(DataWarehouseSavedQuery.objects.get(id=saved_query_id).deleted)

    def test_deactivating_endpoint_with_freshness_keeps_requested_cache_duration(self):
        endpoint = create_endpoint_with_version(
            name="endpoint-deactivate-freshness",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 21600},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_active": False, "data_freshness_seconds": 43200},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        version = endpoint.get_version()
        self.assertIsNone(version.saved_query_id)
        self.assertEqual(version.cache_ttl_seconds, 43200)

    def test_deactivating_endpoint_disables_all_versions_materialization(self):
        """Deactivating the endpoint must tear down every materialized version, not just the current one."""
        endpoint = create_endpoint_with_version(
            name="endpoint-deactivate-all",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )

        # Materialize v1 (current), then bump to v2 via a query change and materialize it too —
        # leaving both versions materialized at once.
        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True},
            format="json",
        )
        self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"query": {"kind": "HogQLQuery", "query": "SELECT event FROM events LIMIT 5"}},
            format="json",
        )
        v1 = endpoint.get_version(1)
        v2 = endpoint.get_version(2)
        self.assertIsNotNone(v1.saved_query_id)
        self.assertIsNotNone(v2.saved_query_id)
        v1_saved_query_id = v1.saved_query_id
        v2_saved_query_id = v2.saved_query_id

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        v1.refresh_from_db()
        v2.refresh_from_db()
        self.assertIsNone(v1.saved_query_id, "non-current version kept its materialization")
        self.assertIsNone(v2.saved_query_id, "current version kept its materialization")
        self.assertTrue(DataWarehouseSavedQuery.objects.get(id=v1_saved_query_id).deleted)
        self.assertTrue(DataWarehouseSavedQuery.objects.get(id=v2_saved_query_id).deleted)
        self.assertIsNone(v1.saved_query_id, "non-current version kept its materialization")
        self.assertIsNone(v2.saved_query_id, "current version kept its materialization")
        self.assertTrue(DataWarehouseSavedQuery.objects.get(id=v1_saved_query_id).deleted)
        self.assertTrue(DataWarehouseSavedQuery.objects.get(id=v2_saved_query_id).deleted)

    def test_enable_materialization_does_not_hijack_user_saved_query(self):
        """A user-created saved query whose name collides with {endpoint}_v{n} must not be taken over."""
        endpoint = create_endpoint_with_version(
            name="hijack-target",
            team=self.team,
            query=self.sample_hogql_query,
            created_by=self.user,
            is_active=True,
        )
        user_query = {"kind": "HogQLQuery", "query": "SELECT 42 AS answer"}
        user_saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="hijack-target_v1",
            query=user_query,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())

        user_saved_query.refresh_from_db()
        self.assertEqual(user_saved_query.query, user_query, "user's saved query was overwritten")
        self.assertFalse(user_saved_query.is_materialized)
        version = endpoint.get_version()
        self.assertIsNone(version.saved_query_id)

    def test_enable_materialization_refuses_a_view_name_a_warehouse_table_holds(self):
        DataWarehouseTable.objects.create(
            team=self.team,
            name="shadowed_v1",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/shadowed/*.parquet",
        )
        endpoint = create_endpoint_with_version(
            name="shadowed",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 'public' AS id"},
            created_by=self.user,
            is_active=True,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertFalse(DataWarehouseSavedQuery.objects.filter(team=self.team, name="shadowed_v1").exists())

    @parameterized.expand(
        [
            ("current_version", {"query": "SELECT id FROM denied_source"}, {}),
            ("explicit_version", {"query": "SELECT id FROM denied_source"}, {"version": 1}),
            (
                "variable_query",
                {
                    "query": "SELECT id FROM denied_source WHERE id = {variables.source_id}",
                    "variables": {
                        "source-id-variable": {
                            "variableId": "source-id-variable",
                            "code_name": "source_id",
                            "value": "abc",
                        }
                    },
                },
                {},
            ),
            (
                "information_schema",
                {
                    "query": "SELECT table_name FROM system.information_schema.columns WHERE table_name = 'denied_source'"
                },
                {},
            ),
            ("information_schema_through_a_view", {"query": "SELECT table_name FROM schema_view"}, {}),
        ]
    )
    def test_enable_materialization_refuses_a_source_the_user_cannot_read(self, _name, query, version_target):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name="denied_source",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/denied-source/*.parquet",
        )
        create_access_control(
            team_id=self.team.pk,
            resource="warehouse_table",
            resource_id=str(table.id),
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )
        schema_view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="schema_view",
            query={"kind": "HogQLQuery", "query": "SELECT table_name FROM system.information_schema.columns"},
            columns={"table_name": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
        )
        sync_saved_query_to_dag(schema_view)
        endpoint = create_endpoint_with_version(
            name="denied-source-endpoint",
            team=self.team,
            query={"kind": "HogQLQuery", **query},
            created_by=self.user,
            is_active=True,
        )

        with mock.patch("posthog.hogql.database.database.feature_enabled_or_false", return_value=True):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_materialized": True, **version_target},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.json())
        self.assertIsNone(endpoint.get_version().saved_query_id)
        self.assertFalse(
            DataWarehouseSavedQuery.objects.filter(team=self.team, name="denied-source-endpoint_v1").exists()
        )

    @parameterized.expand(
        [
            ("description_only", {"description": "renamed"}, status.HTTP_200_OK),
            (
                "description_with_is_materialized",
                {"description": "renamed", "is_materialized": True},
                status.HTTP_200_OK,
            ),
            ("same_freshness", {"data_freshness_seconds": 86400}, status.HTTP_200_OK),
            ("new_freshness", {"data_freshness_seconds": 43200}, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_source_check_on_a_materialized_endpoint_runs_only_when_the_materialization_changes(
        self, _name, payload, expected_status
    ):
        endpoint = create_endpoint_with_version(
            name="materialized-unchanged-endpoint",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            created_by=self.user,
            is_active=True,
        )
        url = f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/"
        enabled = self.client.patch(url, {"is_materialized": True, "data_freshness_seconds": 86400}, format="json")
        self.assertEqual(enabled.status_code, status.HTTP_200_OK, enabled.json())

        with mock.patch(
            "products.endpoints.backend.logic.materialization.assert_user_can_read_saved_query",
            side_effect=PermissionDenied("denied"),
        ):
            response = self.client.patch(url, payload, format="json")

        self.assertEqual(response.status_code, expected_status, response.json())
        self.assertIsNotNone(endpoint.get_version().saved_query_id)

    @parameterized.expand(
        [
            ("description_only", {"description": "renamed"}, status.HTTP_200_OK),
            ("new_freshness", {"data_freshness_seconds": 43200}, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_a_member_denied_the_source_of_a_materialized_variable_query(self, _name, payload, expected_status):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name="later_denied_source",
            columns={"id": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True}},
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/later-denied-source/*.parquet",
        )
        endpoint = create_endpoint_with_version(
            name="later-denied-endpoint",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT id FROM later_denied_source WHERE id = {variables.source_id}",
                "variables": {
                    "source-id-variable": {
                        "variableId": "source-id-variable",
                        "code_name": "source_id",
                        "value": "abc",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        url = f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/"

        with mock.patch("posthog.hogql.database.database.feature_enabled_or_false", return_value=True):
            enabled = self.client.patch(url, {"is_materialized": True, "data_freshness_seconds": 86400}, format="json")
            self.assertEqual(enabled.status_code, status.HTTP_200_OK, enabled.json())
            create_access_control(
                team_id=self.team.pk,
                resource="warehouse_table",
                resource_id=str(table.id),
                access_level="none",
                organization_member_id=self.organization_membership.id,
            )
            response = self.client.patch(url, payload, format="json")

        self.assertEqual(response.status_code, expected_status, response.json())

    @parameterized.expand(
        [
            ("deleted_from_the_warehouse", lambda sq: (sq.revert_materialization(), sq.soft_delete())),
            ("schedule_disabled", lambda sq: type(sq).objects.filter(pk=sq.pk).update(is_materialized=False)),
            ("cadence_cleared", lambda sq: set_declared_target(Node.objects.get(saved_query=sq), None)),
        ]
    )
    def test_source_check_runs_when_the_linked_materialization_is_gone(self, _name, break_materialization):
        endpoint = create_endpoint_with_version(
            name="stale-link-endpoint",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            created_by=self.user,
            is_active=True,
        )
        url = f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/"
        enabled = self.client.patch(url, {"is_materialized": True, "data_freshness_seconds": 86400}, format="json")
        self.assertEqual(enabled.status_code, status.HTTP_200_OK, enabled.json())
        break_materialization(endpoint.get_version().saved_query)

        with mock.patch(
            "products.endpoints.backend.logic.materialization.assert_user_can_read_saved_query",
            side_effect=PermissionDenied("denied"),
        ):
            response = self.client.patch(url, {"description": "renamed", "is_materialized": True}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.json())

    def test_query_change_denied_on_enable_is_refused_without_a_new_version(self):
        endpoint = create_endpoint_with_version(
            name="denied-on-enable-endpoint",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            created_by=self.user,
            is_active=True,
        )

        with mock.patch(
            "products.endpoints.backend.logic.materialization.assert_user_can_read_saved_query",
            side_effect=PermissionDenied("denied"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"query": {"kind": "HogQLQuery", "query": "SELECT 2"}, "is_materialized": True},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.json())
        self.assertEqual(endpoint.versions.count(), 1)
        self.assertEqual(endpoint.get_version().query["query"], "SELECT 1")

    def test_activation_denied_on_enable_leaves_the_endpoint_inactive(self):
        endpoint = create_endpoint_with_version(
            name="inactive-denied-endpoint",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            created_by=self.user,
            is_active=False,
        )

        with mock.patch(
            "products.endpoints.backend.logic.materialization.assert_user_can_read_saved_query",
            side_effect=PermissionDenied("denied"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
                {"is_active": True, "is_materialized": True},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.json())
        endpoint.refresh_from_db()
        self.assertFalse(endpoint.is_active)


@pytest.mark.asyncio
class TestEndpointMaterializationTemporal:
    """Test suite for endpoint materialization with Temporal workflows."""

    @pytest_asyncio.fixture
    async def materialized_endpoint(self, ateam, endpoint):
        """Create a materialized endpoint with saved_query."""
        # Get the version from endpoint (created by the endpoint fixture in conftest.py)
        version = await sync_to_async(endpoint.get_version)()
        assert version is not None

        saved_query = await database_sync_to_async(DataWarehouseSavedQuery.objects.create)(
            team=ateam,
            name=endpoint.name,
            query=version.query,
            is_materialized=True,
            origin=DataWarehouseSavedQuery.Origin.ENDPOINT,
        )
        saved_query.columns = await sync_to_async(saved_query.get_columns)()
        await sync_to_async(saved_query.save)()

        # Link saved_query to version instead of endpoint
        version.saved_query = saved_query
        await sync_to_async(version.save)()

        yield endpoint
