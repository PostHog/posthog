from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from posthog.models import Team
from posthog.models.activity_logging.activity_log import ActivityLog

from products.data_modeling.backend.facade.enums import MaterializationRunTrigger
from products.data_modeling.backend.logic.node_frequency import (
    get_declared_pin,
    get_declared_target,
    set_declared_pin,
    set_declared_target,
)
from products.data_modeling.backend.logic.node_materialization import start_node_materialization
from products.data_modeling.backend.logic.node_suspension import (
    mark_node_suspended,
    suspension_reset_at,
    suspension_state,
)
from products.data_modeling.backend.logic.unchanged_inputs import DATE_PARSING_WARNING, skips_unchanged_builds
from products.data_modeling.backend.models import (
    DAG,
    DataModelingJob,
    DataModelingJobEngine,
    DataWarehouseManagedViewSet,
    Edge,
    Node,
    NodeSubscription,
    NodeType,
)
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.datawarehouse_saved_query_column_annotation import (
    DataWarehouseSavedQueryColumnAnnotation,
)
from products.data_modeling.backend.presentation.views.node import NodeViewSet
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSchema,
    ExternalDataSource,
    WarehouseColumnAnnotation,
)
from products.warehouse_sources.backend.facade.testing import WarehouseAccessControlTestMixin
from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind, ExternalDataSourceType


def _managed_viewset(team: Team) -> DataWarehouseManagedViewSet:
    return DataWarehouseManagedViewSet.objects.create(team=team, kind=DataWarehouseManagedViewSetKind.REVENUE_ANALYTICS)


class TestNodeViewSet(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.dag_id = f"posthog_{self.team.id}"
        self.dag = DAG.objects.create(team=self.team, name=self.dag_id)

        self.saved_query = DataWarehouseSavedQuery.objects.create(
            name="test_view",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
        )

        self.table_node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="events",
            type=NodeType.TABLE,
        )

        self.view_node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            saved_query=self.saved_query,
            type=NodeType.VIEW,
        )

        Edge.objects.create(
            team=self.team,
            dag=self.dag,
            source=self.table_node,
            target=self.view_node,
        )

    def test_list_nodes(self):
        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)

        names = {node["name"] for node in response.json()["results"]}
        self.assertEqual(names, {"events", "test_view"})

    @parameterized.expand(["saved_query", "warehouse_table", "posthog_table", "metric"])
    def test_retrieve_node_by_backing_resource(self, lookup):
        if lookup == "saved_query":
            resource_id = self.saved_query.id
            expected_node = self.view_node
        elif lookup == "metric":
            resource_id = uuid4()
            expected_node = Node.objects.create(
                team=self.team, dag=self.dag, name="revenue", type=NodeType.METRIC, metric_id=resource_id
            )
        elif lookup == "warehouse_table":
            resource_id = uuid4()
            self.table_node.properties = {"origin": "warehouse", "warehouse_table_id": str(resource_id)}
            self.table_node.save(update_fields=["properties"])
            expected_node = self.table_node
        else:
            resource_id = self.table_node.name
            self.table_node.properties = {"origin": "posthog"}
            self.table_node.save(update_fields=["properties"])
            expected_node = self.table_node

        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{resource_id}/?lookup={lookup}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], str(expected_node.id))

    def test_soft_deleting_a_saved_query_deletes_its_node_and_unread_parents(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.saved_query.soft_delete()

        self.assertFalse(Node.objects.filter(id__in=[self.view_node.id, self.table_node.id]).exists())

    def _node_payload(self) -> dict:
        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()

    @parameterized.expand(
        [
            ("legacy_duckgres", DataModelingJobEngine.LEGACY_DUCKGRES),
            ("managed_warehouse", DataModelingJobEngine.MANAGED_WAREHOUSE),
        ]
    )
    def test_a_shadow_failure_does_not_mark_a_served_model_failed(self, _name: str, shadow_engine: str):
        """The shadow run finishes after the serving one, so reading the newest job of any engine
        would report a model that served fine as failed."""
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.COMPLETED,
            engine=DataModelingJobEngine.CLICKHOUSE,
            last_run_at=timezone.now() - timedelta(minutes=10),
        )
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.FAILED,
            engine=shadow_engine,
            last_run_at=timezone.now(),
        )

        self.assertEqual(self._node_payload()["last_run_status"], "Completed")

    def test_the_reported_error_belongs_to_the_run_that_reported_the_status(self):
        """The saved query's latest_error is a v1 field the DAG path never writes, so the error
        has to come off the job or the attention table shows a failure with no reason."""
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.FAILED,
            error="Code: 241. Memory limit exceeded",
            last_run_at=timezone.now(),
        )

        payload = self._node_payload()

        self.assertEqual(payload["last_run_status"], "Failed")
        self.assertEqual(payload["last_run_error"], "Code: 241. Memory limit exceeded")

    def test_a_model_that_last_succeeded_reports_no_error(self):
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.FAILED,
            error="an old failure",
            last_run_at=timezone.now() - timedelta(hours=2),
        )
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.COMPLETED,
            last_run_at=timezone.now(),
        )

        self.assertIsNone(self._node_payload()["last_run_error"])

    def test_a_skipped_run_is_reported_over_the_stored_status(self):
        """Skipped jobs are written straight to the job table, so the stored status still holds the
        success before them."""
        self.view_node.properties = {"system": {"last_run_status": "Completed"}}
        self.view_node.save(update_fields=["properties"])
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.SKIPPED,
            last_run_at=timezone.now(),
        )

        self.assertEqual(self._node_payload()["last_run_status"], "Skipped")

    def test_last_run_at_reports_the_newest_success_not_a_failed_run(self):
        """The stored stamp is written on failures too, so trusting it would report a broken model
        as freshly refreshed."""
        succeeded_at = timezone.now() - timedelta(hours=3)
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.COMPLETED,
            last_run_at=succeeded_at,
        )
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.FAILED,
            last_run_at=timezone.now(),
        )
        self.view_node.properties = {"system": {"last_run_at": timezone.now().isoformat()}}
        self.view_node.save(update_fields=["properties"])

        payload = self._node_payload()
        self.assertEqual(payload["last_run_status"], "Failed")
        self.assertEqual(payload["last_run_at"][:16], succeeded_at.isoformat()[:16])

    @parameterized.expand([("failed_history", True), ("no_history", False)])
    def test_legacy_last_run_at_is_used_only_without_job_history(self, _name: str, has_failed_job: bool):
        legacy_run_at = timezone.now() - timedelta(days=1)
        self.view_node.properties = {"system": {"last_run_at": legacy_run_at.isoformat()}}
        self.view_node.save(update_fields=["properties"])
        if has_failed_job:
            DataModelingJob.objects.create(
                team=self.team,
                saved_query=self.saved_query,
                status=DataModelingJob.Status.FAILED,
                last_run_at=timezone.now(),
            )

        self.assertEqual(self._node_payload()["last_run_at"], None if has_failed_job else legacy_run_at.isoformat())

    @parameterized.expand([("list",), ("retrieve",)])
    def test_nodes_report_status_from_the_latest_job(self, endpoint: str):
        """The node carries no status of its own, so both reads have to take it off the newest job."""
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.COMPLETED,
            last_run_at=timezone.now() - timedelta(hours=2),
        )
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.saved_query,
            status=DataModelingJob.Status.FAILED,
            last_run_at=timezone.now(),
        )

        base = f"/api/environments/{self.team.id}/data_modeling_nodes/"
        if endpoint == "list":
            response = self.client.get(base)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            statuses = {node["name"]: node["last_run_status"] for node in response.json()["results"]}
        else:
            statuses = {}
            for node in (self.view_node, self.table_node):
                response = self.client.get(f"{base}{node.id}/")
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                statuses[response.json()["name"]] = response.json()["last_run_status"]

        self.assertEqual(statuses["test_view"], "Failed")
        self.assertIsNone(statuses["events"])

    def test_list_nodes_filters_by_team(self):
        other_team = Team.objects.create(organization=self.organization)
        other_dag = DAG.objects.create(team=other_team, name=f"posthog_{other_team.id}")
        Node.objects.create(
            team=other_team,
            dag=other_dag,
            name="other_table",
            type=NodeType.TABLE,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)

    def test_get_node(self):
        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["name"], "test_view")
        self.assertEqual(response.json()["type"], "view")

    @parameterized.expand(
        [
            (
                "warehouse",
                {"origin": "warehouse", "warehouse_table_id": "dbd0dfd6-ae37-4733-a065-0f2601ac3a67"},
                "warehouse",
                "dbd0dfd6-ae37-4733-a065-0f2601ac3a67",
            ),
            ("posthog", {"origin": "posthog"}, "posthog", None),
            ("empty", {}, None, None),
            ("malformed", {"origin": "other", "warehouse_table_id": "not-a-uuid"}, None, None),
        ]
    )
    def test_get_node_exposes_valid_table_identity(self, _name, properties, origin, warehouse_table_id):
        self.table_node.properties = properties
        self.table_node.save(update_fields=["properties"])

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/{self.table_node.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["origin"], origin)
        self.assertEqual(response.json()["warehouse_table_id"], warehouse_table_id)

    def test_get_node_includes_upstream_downstream_counts(self):
        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["upstream_count"], 0)
        self.assertEqual(response.json()["downstream_count"], 0)

    @parameterized.expand(
        [
            ("target", timedelta(hours=6), "6hour"),
            ("no_target", None, None),
        ]
    )
    def test_node_sync_interval_reads_the_node_target(
        self,
        _name: str,
        target: timedelta | None,
        expected: str | None,
    ):
        if target is not None:
            set_declared_target(self.view_node, target)

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["sync_interval"], expected)

    def test_run_requires_direction(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/run/",
            {},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("direction", response.json()["error"])

    def test_run_rejects_invalid_direction(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/run/",
            {"direction": "invalid"},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_run_rejects_table_nodes(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.table_node.id}/run/",
            {"direction": "upstream"},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("table", response.json()["error"].lower())

    @parameterized.expand(
        [("upstream_from_a_reader", "upstream", False), ("downstream_from_a_managed_view", "downstream", True)]
    )
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_a_run_stays_on_the_side_of_a_managed_view_it_started_from(
        self, _name, direction, start_from_managed_view, mock_sync_connect
    ):
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client
        managed_node = self._create_managed_node()
        Edge.objects.create(team=self.team, dag=self.dag, source=managed_node, target=self.view_node)
        start = managed_node if start_from_managed_view else self.view_node

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.post(
                f"/api/environments/{self.team.id}/data_modeling_nodes/{start.id}/run/",
                {"direction": direction},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["node_ids"], [str(start.id)])
        mock_client.start_workflow.assert_called_once()

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_downstream_starts_workflow(self, mock_sync_connect):
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/run/",
            {"direction": "downstream"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_client.start_workflow.assert_called_once()

    def test_materialize_rejects_table_nodes(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.table_node.id}/materialize/",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("table", response.json()["error"].lower())

    def _suspend(self, node: Node) -> None:
        mark_node_suspended(node, engine="clickhouse", reason="boom", job_id=str(uuid4()), fingerprint=None)
        node.save()

    def test_suspended_node_reports_its_state_and_can_be_resumed(self):
        self._suspend(self.view_node)

        detail = f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/"
        self.assertEqual(self.client.get(detail).json()["suspended"]["clickhouse"]["reason"], "boom")

        response = self.client.post(f"{detail}resume/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(detail).json()["suspended"], {})

    def _view_node(self, name: str, *job_statuses: str) -> Node:
        saved_query = DataWarehouseSavedQuery.objects.create(
            name=name, team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        for minutes_ago, job_status in enumerate(reversed(job_statuses)):
            DataModelingJob.objects.create(
                team=self.team,
                saved_query=saved_query,
                status=job_status,
                engine=DataModelingJobEngine.CLICKHOUSE,
                last_run_at=timezone.now() - timedelta(minutes=minutes_ago),
            )
        return Node.objects.create(team=self.team, dag=self.dag, saved_query=saved_query, type=NodeType.VIEW)

    def test_attention_count_counts_failed_and_suspended_models_once(self):
        self._view_node("failing", DataModelingJob.Status.COMPLETED, DataModelingJob.Status.FAILED)
        self._view_node("recovered", DataModelingJob.Status.FAILED, DataModelingJob.Status.COMPLETED)
        self._suspend(self._view_node("failing_and_suspended", DataModelingJob.Status.FAILED))
        self._suspend(self._view_node("suspended"))
        legacy = self._view_node("legacy_failure")
        legacy.properties = {"system": {"last_run_status": "Failed"}}
        legacy.save(update_fields=["properties"])

        response = self.client.get(f"/api/projects/{self.team.id}/data_modeling_nodes/attention_count/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"count": 4})

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_resumes_every_node_it_was_asked_to_run(self, mock_sync_connect):
        # A suspended node is skipped by ExecuteDAGWorkflow, so without this the button is a no-op.
        mock_sync_connect.return_value = AsyncMock()
        downstream = Node.objects.create(
            team=self.team,
            dag=self.dag,
            saved_query=DataWarehouseSavedQuery.objects.create(
                name="downstream_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
            ),
            type=NodeType.VIEW,
        )
        Edge.objects.create(team=self.team, dag=self.dag, source=self.view_node, target=downstream)
        self._suspend(self.view_node)
        self._suspend(downstream)

        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/run/",
            {"direction": "downstream"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.view_node.refresh_from_db()
        downstream.refresh_from_db()
        self.assertEqual(suspension_state(self.view_node), {})
        self.assertEqual(suspension_state(downstream), {})

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_materialize_resumes_the_node(self, mock_sync_connect):
        mock_sync_connect.return_value = AsyncMock()
        self._suspend(self.view_node)

        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/materialize/",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.view_node.refresh_from_db()
        self.assertEqual(suspension_state(self.view_node), {})

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_materialization_without_resume_keeps_the_node_suspended(self, mock_sync_connect):
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client
        self._suspend(self.view_node)
        before = suspension_state(self.view_node)

        start_node_materialization(self.view_node, trigger=MaterializationRunTrigger.ENDPOINT, resume=False)

        self.view_node.refresh_from_db()
        self.assertEqual(suspension_state(self.view_node), before)
        self.assertIsNone(suspension_reset_at(self.view_node, "clickhouse"))
        self.assertEqual(mock_client.start_workflow.call_args[0][0], "data-modeling-materialize-view")

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_run_starts_the_execute_dag_workflow(self, mock_sync_connect):
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/run/",
            {"direction": "upstream"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_args = mock_client.start_workflow.call_args
        self.assertEqual(call_args[0][0], "data-modeling-execute-dag")
        workflow_inputs = call_args[0][1]
        self.assertEqual(workflow_inputs["manually_triggered_by_id"], self.user.pk)
        self.assertEqual(workflow_inputs["trigger"], "manual")
        self.assertIsNotNone(workflow_inputs["requested_at"])

    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_materialize_starts_the_materialize_view_workflow(self, mock_sync_connect):
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client

        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/materialize/",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        call_args = mock_client.start_workflow.call_args
        self.assertEqual(call_args[0][0], "data-modeling-materialize-view")
        self.assertEqual(call_args[0][1]["trigger"], "manual")
        self.assertIsNotNone(call_args[0][1]["requested_at"])
        self.assertEqual(call_args.kwargs["id"], f"materialize-view-{self.view_node.id}")
        self.assertEqual(call_args.kwargs["id_conflict_policy"], WorkflowIDConflictPolicy.USE_EXISTING)
        self.assertEqual(call_args.kwargs["id_reuse_policy"], WorkflowIDReusePolicy.ALLOW_DUPLICATE)
        self.assertEqual(call_args.kwargs["retry_policy"].maximum_attempts, 1)

    @parameterized.expand(
        [
            ("materialize", "post", "materialize/", None),
            ("set_a_cadence", "patch", "", {"sync_frequency": "24hour"}),
        ]
    )
    @patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag")
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_a_view_that_names_the_window_start_passes_the_read_access_check(
        self, _name, method, path, payload, mock_sync_connect, _reconcile
    ):
        mock_sync_connect.return_value = AsyncMock()
        self.saved_query.query = {
            "kind": "HogQLQuery",
            "query": "SELECT event, timestamp FROM events "
            "WHERE timestamp >= ifNull({incremental_window_start}, toDateTime('1970-01-01'))",
        }
        self.saved_query.save()

        response = getattr(self.client, method)(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/{path}",
            data=payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    @parameterized.expand(
        [
            ("materialize", {}, DataModelingJob.Status.COMPLETED, status.HTTP_200_OK),
            ("run", {"direction": "downstream"}, DataModelingJob.Status.COMPLETED, status.HTTP_200_OK),
            ("materialize", {}, DataModelingJob.Status.RUNNING, status.HTTP_409_CONFLICT),
            ("run", {"direction": "downstream"}, DataModelingJob.Status.RUNNING, status.HTTP_409_CONFLICT),
        ]
    )
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_a_manual_run_from_a_browser_session_is_refused_only_while_a_run_is_in_progress(
        self, action, body, job_status, expected_status, mock_sync_connect
    ):
        mock_client = AsyncMock()
        mock_sync_connect.return_value = mock_client
        self.view_node.type = NodeType.MAT_VIEW
        self.view_node.save(update_fields=["type"])
        job = DataModelingJob.objects.create(
            team=self.team,
            saved_query=self.view_node.saved_query,
            status=job_status,
            engine=DataModelingJobEngine.CLICKHOUSE,
        )
        DataModelingJob.objects.filter(id=job.id).update(created_at=timezone.now() - timedelta(minutes=5))

        response = self.client.post(
            f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/{action}/",
            body,
        )

        self.assertEqual(response.status_code, expected_status, response.content)
        self.assertEqual(mock_client.start_workflow.call_count, 1 if expected_status == status.HTTP_200_OK else 0)

    def test_lineage_returns_subgraph(self):
        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?node_id={self.view_node.id}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        node_ids = {n["id"] for n in response.json()["nodes"]}
        self.assertIn(str(self.view_node.id), node_ids)
        self.assertIn(str(self.table_node.id), node_ids)
        edge_source_ids = {e["source_id"] for e in response.json()["edges"]}
        self.assertIn(str(self.table_node.id), edge_source_ids)

    def test_lineage_by_saved_query_id(self):
        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?saved_query_id={self.view_node.saved_query_id}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        node_ids = {n["id"] for n in response.json()["nodes"]}
        self.assertIn(str(self.view_node.id), node_ids)
        self.assertIn(str(self.table_node.id), node_ids)

    def test_lineage_requires_node_id_or_saved_query_id(self):
        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(["node_id", "saved_query_id", "metric_id"])
    def test_lineage_invalid_uuid_returns_400(self, lookup_param):
        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?{lookup_param}=not-a-uuid"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(["node_id", "saved_query_id", "metric_id"])
    def test_lineage_does_not_leak_other_teams_nodes(self, lookup_param):
        other_team = Team.objects.create(organization=self.organization)
        other_dag = DAG.objects.create(team=other_team, name=f"posthog_{other_team.id}")
        other_saved_query = DataWarehouseSavedQuery.objects.create(
            name="other_view", team=other_team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        other_node = Node.objects.create(
            team=other_team, dag=other_dag, saved_query=other_saved_query, type=NodeType.VIEW
        )
        other_metric_node = Node.objects.create(
            team=other_team,
            dag=other_dag,
            name="other_metric",
            type=NodeType.METRIC,
            metric_id=uuid4(),
        )

        lookup_value = {
            "node_id": other_node.id,
            "saved_query_id": other_saved_query.id,
            "metric_id": other_metric_node.metric_id,
        }[lookup_param]
        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?{lookup_param}={lookup_value}"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_lineage_multi_level(self):
        sq_b = DataWarehouseSavedQuery.objects.create(
            name="view_b", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        sq_c = DataWarehouseSavedQuery.objects.create(
            name="view_c", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        view_b = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="view_b",
            type=NodeType.VIEW,
            saved_query=sq_b,
        )
        view_c = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="view_c",
            type=NodeType.VIEW,
            saved_query=sq_c,
        )
        Edge.objects.create(team=self.team, dag=self.dag, source=self.view_node, target=view_b)
        Edge.objects.create(team=self.team, dag=self.dag, source=view_b, target=view_c)

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?node_id={view_b.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        node_ids = {n["id"] for n in response.json()["nodes"]}
        self.assertIn(str(self.table_node.id), node_ids)
        self.assertIn(str(self.view_node.id), node_ids)
        self.assertIn(str(view_b.id), node_ids)
        self.assertIn(str(view_c.id), node_ids)

    def test_lineage_query_count_does_not_grow_with_nodes_or_depth(self):
        view_b = self._view_node("view_b")
        Edge.objects.create(team=self.team, dag=self.dag, source=self.view_node, target=view_b)
        parent = self._view_node("child_0")
        Edge.objects.create(team=self.team, dag=self.dag, source=view_b, target=parent)
        url = f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?node_id={view_b.id}"
        self.client.get(url)
        with CaptureQueriesContext(connection) as baseline:
            self.client.get(url)

        for index in range(1, 4):
            child = self._view_node(f"child_{index}")
            Edge.objects.create(team=self.team, dag=self.dag, source=parent, target=child)
            parent = child
        with CaptureQueriesContext(connection) as larger:
            response = self.client.get(url)

        counts = {node["name"]: (node["upstream_count"], node["downstream_count"]) for node in response.json()["nodes"]}
        self.assertEqual(counts["view_b"], (1, 4))
        self.assertEqual(counts["child_0"], (2, 3))
        self.assertEqual(len(larger.captured_queries), len(baseline.captured_queries))

    def test_lineage_no_dependencies(self):
        sq_standalone = DataWarehouseSavedQuery.objects.create(
            name="standalone", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        standalone = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="standalone",
            type=NodeType.VIEW,
            saved_query=sq_standalone,
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?node_id={standalone.id}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["nodes"]), 1)
        self.assertEqual(response.json()["nodes"][0]["id"], str(standalone.id))
        self.assertEqual(len(response.json()["edges"]), 0)

    def test_lineage_filters_by_team(self):
        other_team = Team.objects.create(organization=self.organization)
        other_dag = DAG.objects.create(team=other_team, name=f"posthog_{other_team.id}")
        other_table = Node.objects.create(
            team=other_team,
            dag=other_dag,
            name="other_table",
            type=NodeType.TABLE,
        )
        other_sq = DataWarehouseSavedQuery.objects.create(
            name="other_view", team=other_team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        other_view = Node.objects.create(
            team=other_team,
            dag=other_dag,
            name="other_view",
            type=NodeType.VIEW,
            saved_query=other_sq,
        )
        Edge.objects.create(
            team=other_team,
            dag=other_dag,
            source=other_table,
            target=other_view,
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?node_id={self.view_node.id}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        node_ids = {n["id"] for n in response.json()["nodes"]}
        self.assertNotIn(str(other_table.id), node_ids)
        self.assertNotIn(str(other_view.id), node_ids)

    @parameterized.expand(["put", "patch"])
    def test_saved_query_id_cannot_be_bound_to_other_teams_query(self, method):
        other_team = Team.objects.create(organization=self.organization)
        foreign_sq = DataWarehouseSavedQuery.objects.create(
            name="leaked_name",
            team=other_team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
        )

        original_saved_query_id = self.view_node.saved_query_id
        url = f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/"
        if method == "patch":
            response = self.client.patch(url, data={"saved_query_id": str(foreign_sq.id)}, format="json")
        else:
            response = self.client.put(
                url,
                data={
                    "name": "test_view",
                    "type": NodeType.VIEW,
                    "saved_query_id": str(foreign_sq.id),
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.view_node.refresh_from_db()
        self.assertEqual(self.view_node.saved_query_id, original_saved_query_id)
        self.assertNotEqual(self.view_node.name, foreign_sq.name)

    def _create_managed_node(self) -> Node:
        sq = DataWarehouseSavedQuery.objects.create(
            name="managed_view",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
            managed_viewset=_managed_viewset(self.team),
        )
        return Node.objects.create(team=self.team, dag=self.dag, saved_query=sq, type=NodeType.VIEW)

    @parameterized.expand(["node", "edge"])
    def test_deleting_the_last_reader_of_a_table_deletes_the_table_node(self, deleted):
        if deleted == "node":
            url = f"/api/environments/{self.team.id}/data_modeling_nodes/{self.view_node.id}/"
        else:
            edge = Edge.objects.get(source=self.table_node, target=self.view_node)
            url = f"/api/environments/{self.team.id}/data_modeling_edges/{edge.id}/"

        response = self.client.delete(url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Node.objects.filter(id=self.table_node.id).exists())

    @parameterized.expand([("managed_view", False), ("table_a_managed_view_reads", True)])
    def test_cannot_delete_node_of_managed_view(self, _name, delete_the_table):
        managed_node = self._create_managed_node()
        Edge.objects.create(team=self.team, dag=self.dag, source=self.table_node, target=managed_node)
        node = self.table_node if delete_the_table else managed_node

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.delete(f"/api/environments/{self.team.id}/data_modeling_nodes/{node.id}/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(Node.objects.filter(id=node.id).exists())

    @parameterized.expand([("flag_off", False), ("flag_on", True)])
    def test_managed_view_nodes_show_only_with_the_managed_viewsets_flag(self, _name, flag_enabled):
        managed_node = self._create_managed_node()
        Edge.objects.create(team=self.team, dag=self.dag, source=self.table_node, target=managed_node)

        with patch("posthoganalytics.feature_enabled", return_value=flag_enabled):
            list_response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/")
            lineage_response = self.client.get(
                f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?node_id={self.table_node.id}"
            )
            detail_response = self.client.get(
                f"/api/environments/{self.team.id}/data_modeling_nodes/{managed_node.id}/"
            )

        listed_ids = {node["id"] for node in list_response.json()["results"]}
        lineage = lineage_response.json()
        lineage_ids = {node["id"] for node in lineage["nodes"]}
        self.assertEqual(str(managed_node.id) in listed_ids, flag_enabled)
        self.assertIn(str(self.table_node.id), listed_ids)
        self.assertEqual(str(managed_node.id) in lineage_ids, flag_enabled)
        self.assertEqual(len(lineage["edges"]), 2 if flag_enabled else 1)
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK if flag_enabled else status.HTTP_404_NOT_FOUND)

    def _node_url(self, node: Node) -> str:
        return f"/api/environments/{self.team.id}/data_modeling_nodes/{node.id}/"

    def _give_the_view_a_consumer(self, consumer_target: timedelta, *, reads_the_table_too: bool = False) -> Node:
        self.view_node.type = NodeType.MAT_VIEW
        self.view_node.save(update_fields=["type"])
        consumer = Node.objects.create(
            team=self.team,
            dag=self.dag,
            saved_query=DataWarehouseSavedQuery.objects.create(
                name="consumer_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
            ),
            type=NodeType.MAT_VIEW,
        )
        Edge.objects.create(team=self.team, dag=self.dag, source=self.view_node, target=consumer)
        if reads_the_table_too:
            Edge.objects.create(team=self.team, dag=self.dag, source=self.table_node, target=consumer)
        set_declared_target(consumer, consumer_target)
        return consumer

    def _patch_cadence(self, node: Node, payload: dict):
        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            return self.client.patch(self._node_url(node), data=payload, format="json")

    def test_a_pinned_view_keeps_a_cadence_slower_than_its_consumer_until_unpinned(self):
        self._give_the_view_a_consumer(timedelta(hours=6), reads_the_table_too=True)

        bounds = self.client.get(f"{self._node_url(self.view_node)}frequency_bounds/").json()
        options = {option["cadence"]: option for option in bounds["options"]}
        self.assertFalse(bounds["pinned"])
        self.assertEqual([view["name"] for view in options["24hour"]["delays_if_pinned"]], ["consumer_view"])
        self.assertEqual(options["6hour"]["delays_if_pinned"], [])
        # Unpinned, the consumer's 6h demand wins, so the preview of unpinning a daily view is 6h
        self.assertEqual((options["24hour"]["unpinned_cadence"], options["6hour"]["unpinned_cadence"]), ("6hour",) * 2)

        # Without the pin the consumer's 6h demand refuses a daily cadence, so both have to land together.
        self.assertEqual(self._patch_cadence(self.view_node, {"sync_frequency": "24hour"}).status_code, 400)
        pinned = self._patch_cadence(self.view_node, {"sync_frequency": "24hour", "pinned": True})
        self.assertEqual(pinned.status_code, 200, pinned.json())
        self.assertEqual((pinned.json()["sync_interval"], pinned.json()["pinned"]), ("24hour", True))
        self.view_node.refresh_from_db()
        self.assertEqual(
            (get_declared_target(self.view_node), get_declared_pin(self.view_node)), (timedelta(days=1), True)
        )
        self.assertTrue(self.client.get(f"{self._node_url(self.view_node)}frequency_bounds/").json()["pinned"])
        log = ActivityLog.objects.get(scope="DataWarehouseSavedQuery", item_id=str(self.saved_query.id))
        assert log.detail is not None
        changes = {change["field"]: (change["before"], change["after"]) for change in log.detail["changes"]}
        self.assertEqual(
            changes, {"sync_frequency_interval": (None, "1 day, 0:00:00"), "sync_frequency_pinned": (False, True)}
        )

        unpinned = self._patch_cadence(self.view_node, {"pinned": False})
        self.assertEqual(unpinned.status_code, 200, unpinned.json())
        self.assertFalse(unpinned.json()["pinned"])
        self.view_node.refresh_from_db()
        self.assertEqual(
            (get_declared_target(self.view_node), get_declared_pin(self.view_node)), (timedelta(days=1), False)
        )

    @parameterized.expand([("unpinned", False, "6hour"), ("pinned", True, "24hour")])
    def test_list_reports_the_cadence_a_view_runs_at(self, _name, pinned, expected):
        self._give_the_view_a_consumer(timedelta(hours=6), reads_the_table_too=True)
        set_declared_target(self.view_node, timedelta(days=1))
        set_declared_pin(self.view_node, pinned)

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        listed = next(node for node in response.json()["results"] if node["id"] == str(self.view_node.id))
        self.assertEqual((listed["sync_interval"], listed["effective_sync_interval"]), ("24hour", expected))

    def test_a_cadence_write_clears_the_legacy_saved_query_interval(self):
        DataWarehouseSavedQuery.objects.filter(pk=self.saved_query.pk).update(
            sync_frequency_interval=timedelta(hours=12)
        )
        set_declared_target(self.view_node, timedelta(hours=6))

        response = self._patch_cadence(self.view_node, {"sync_frequency": "never"})

        self.assertEqual(response.status_code, 200, response.json())
        self.assertIsNone(response.json()["sync_interval"])
        self.saved_query.refresh_from_db()
        self.assertIsNone(self.saved_query.sync_frequency_interval)

    @parameterized.expand(
        [
            ("consumer_reads_only_this_view", False, {"6hour": None, "24hour": "consumer_view"}),
            ("consumer_has_a_fresher_input", True, {"6hour": None, "24hour": None}),
        ]
    )
    def test_a_pin_that_strands_a_downstream_view_is_marked_and_refused(
        self, _name, reads_the_table_too, expected_blockers
    ):
        self._give_the_view_a_consumer(timedelta(hours=6), reads_the_table_too=reads_the_table_too)

        bounds = self.client.get(f"{self._node_url(self.view_node)}frequency_bounds/").json()
        blockers = {
            option["cadence"]: option["pin_blocked_by"] and option["pin_blocked_by"]["name"]
            for option in bounds["options"]
            if option["cadence"] in expected_blockers
        }
        self.assertEqual(blockers, expected_blockers)

        response = self._patch_cadence(self.view_node, {"sync_frequency": "24hour", "pinned": True})
        if expected_blockers["24hour"] is None:
            self.assertEqual(response.status_code, 200, response.json())
            return
        self.assertEqual(response.status_code, 400, response.json())
        self.assertEqual(
            response.json()["detail"],
            "Can't pin this view to 1 day: downstream view consumer_view refreshes every 6 hours and has no "
            "fresher input than this view. Slow down consumer_view first, or pin a faster cadence.",
        )
        self.view_node.refresh_from_db()
        self.assertEqual((get_declared_target(self.view_node), get_declared_pin(self.view_node)), (None, False))

    @parameterized.expand(
        [
            ("no_cadence_yet", {"pinned": True}),
            ("cadence_cleared_in_the_same_write", {"sync_frequency": "never", "pinned": True}),
        ]
    )
    def test_pinning_needs_a_cadence(self, _name, payload):
        response = self._patch_cadence(self.view_node, payload)

        self.assertEqual(response.status_code, 400, response.json())
        self.view_node.refresh_from_db()
        self.assertFalse(get_declared_pin(self.view_node))

    def _skip_unchanged_changes(self) -> list[dict[str, bool]]:
        return [
            {"before": change["before"], "after": change["after"]}
            for log in ActivityLog.objects.filter(
                scope="DataWarehouseSavedQuery", item_id=str(self.saved_query.id)
            ).order_by("created_at")
            for change in (log.detail or {}).get("changes", [])
            if change["field"] == "skip_unchanged_builds"
        ]

    def test_a_materialized_view_opts_in_and_out_of_skipping_unchanged_builds(self):
        self.view_node.type = NodeType.MAT_VIEW
        self.view_node.properties = {"system": {"last_run_status": "Completed"}}
        self.view_node.save(update_fields=["type", "properties"])
        node_in_another_dag = Node.objects.create(
            team=self.team,
            dag=DAG.objects.create(team=self.team, name="another_dag"),
            saved_query=self.saved_query,
            type=NodeType.MAT_VIEW,
        )
        self.assertFalse(self._node_payload()["skip_unchanged_builds"])

        for enabled in (True, True, False):
            response = self.client.patch(
                self._node_url(self.view_node), data={"skip_unchanged_builds": enabled}, format="json"
            )
            self.assertEqual(response.status_code, 200, response.json())
            self.assertEqual(response.json()["skip_unchanged_builds"], enabled)
            self.view_node.refresh_from_db()
            node_in_another_dag.refresh_from_db()
            self.assertEqual(
                self.view_node.properties["system"],
                {"last_run_status": "Completed", **({"skip_unchanged_builds": True} if enabled else {})},
            )
            self.assertEqual(skips_unchanged_builds(node_in_another_dag.properties), enabled)

        # A write that changes nothing logs nothing.
        self.assertEqual(
            self._skip_unchanged_changes(), [{"before": False, "after": True}, {"before": True, "after": False}]
        )

    def test_opting_in_keeps_what_a_run_stored_after_the_request_read_the_node(self):
        self.view_node.type = NodeType.MAT_VIEW
        self.view_node.save(update_fields=["type"])
        read_node = NodeViewSet.get_object

        def read_then_a_run_finishes(viewset: NodeViewSet) -> Node:
            node = read_node(viewset)
            Node.objects.filter(pk=node.pk).update(properties={"system": {"last_run_status": "Completed"}})
            return node

        with patch.object(NodeViewSet, "get_object", read_then_a_run_finishes):
            response = self.client.patch(
                self._node_url(self.view_node), data={"skip_unchanged_builds": True}, format="json"
            )

        self.assertEqual(response.status_code, 200, response.json())
        self.view_node.refresh_from_db()
        self.assertEqual(
            self.view_node.properties["system"], {"last_run_status": "Completed", "skip_unchanged_builds": True}
        )

    @parameterized.expand([(NodeType.VIEW,), (NodeType.ENDPOINT,), (NodeType.TABLE,)])
    def test_only_a_materialized_view_can_skip_unchanged_builds(self, node_type):
        node = self.table_node if node_type == NodeType.TABLE else self.view_node
        node.type = node_type
        node.save(update_fields=["type"])

        written = self.client.patch(self._node_url(node), data={"skip_unchanged_builds": True}, format="json")
        checked = self.client.get(f"{self._node_url(node)}skip_unchanged_eligibility/")

        self.assertEqual((written.status_code, checked.status_code), (400, 400), (written.json(), checked.json()))
        self.assertEqual(written.json()["attr"], "skip_unchanged_builds")
        # A client that sends back the false it read, as a full PUT does, is not refused.
        cleared = self.client.patch(self._node_url(node), data={"skip_unchanged_builds": False}, format="json")
        self.assertEqual(cleared.status_code, 200, cleared.json())
        node.refresh_from_db()
        self.assertNotIn("skip_unchanged_builds", node.properties.get("system", {}))
        self.assertEqual(self._skip_unchanged_changes(), [])

    def _synced_import(self, name: str) -> None:
        credential = DataWarehouseCredential.objects.create(team=self.team, access_key="fake", access_secret="fake")
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
            prefix="",
        )
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name=name,
            format="Parquet",
            credential=credential,
            url_pattern=f"https://example.com/{name}/*.parquet",
            columns={
                "id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "schema_valid": True},
                "seen": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True},
            },
            external_data_source=source,
        )
        ExternalDataSchema.objects.create(
            name=name,
            team=self.team,
            source=source,
            table=table,
            last_synced_at=datetime(2026, 8, 1, 12, tzinfo=UTC),
            initial_sync_complete=True,
        )

    @parameterized.expand(
        [
            (
                "reads_a_posthog_table",
                "SELECT distinct_id FROM events",
                200,
                {"eligible": False, "reason": "reads events, which is not an import or a model", "warnings": []},
            ),
            (
                "parses_dates_from_text",
                "SELECT id, toDateTime(seen) AS seen_at FROM orders_raw",
                200,
                {"eligible": True, "reason": None, "warnings": [DATE_PARSING_WARNING]},
            ),
            # The check cannot tell a broken query from one that failed to compile for a moment.
            ("does_not_resolve", "SELECT missing_column FROM orders_raw", 400, None),
        ]
    )
    def test_skip_unchanged_eligibility_says_why_a_view_always_builds_or_may_drift(
        self, _name, query, expected_status, expected
    ):
        self._synced_import("orders_raw")
        self.view_node.type = NodeType.MAT_VIEW
        self.view_node.save(update_fields=["type"])
        self.saved_query.query = {"query": query, "kind": "HogQLQuery"}
        self.saved_query.table = DataWarehouseTable.objects.create(
            team=self.team, name="test_view", format="Parquet", url_pattern="https://example.com/test_view/*.parquet"
        )
        self.saved_query.save()

        response = self.client.get(f"{self._node_url(self.view_node)}skip_unchanged_eligibility/")

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected is not None:
            self.assertEqual(response.json(), expected)

    @parameterized.expand(["table", "managed_view"])
    def test_cadence_is_only_writable_on_views_the_team_owns(self, kind):
        node = self.table_node if kind == "table" else self._create_managed_node()

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self._patch_cadence(node, {"sync_frequency": "24hour", "pinned": True})

        self.assertEqual(response.status_code, 400, response.json())
        node.refresh_from_db()
        self.assertEqual((get_declared_target(node), get_declared_pin(node)), (None, False))

    def test_cannot_patch_node_of_managed_view(self):
        node = self._create_managed_node()

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/data_modeling_nodes/{node.id}/",
                data={"description": "changed"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        node.refresh_from_db()
        self.assertFalse(
            DataWarehouseSavedQueryColumnAnnotation.objects.for_team(self.team.id)
            .filter(saved_query=node.saved_query)
            .exists()
        )


class TestMetricNodeAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.dag = DAG.objects.create(team=self.team, name=f"posthog_{self.team.id}")
        self.table_node = Node.objects.create(team=self.team, dag=self.dag, name="events", type=NodeType.TABLE)
        self.saved_query = DataWarehouseSavedQuery.objects.create(
            name="accounts", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        self.view_node = Node.objects.create(
            team=self.team, dag=self.dag, saved_query=self.saved_query, type=NodeType.VIEW
        )
        self.metric_node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="weekly_active_accounts",
            type=NodeType.METRIC,
            metric_id=uuid4(),
        )
        Edge.objects.create(team=self.team, dag=self.dag, source=self.table_node, target=self.view_node)
        Edge.objects.create(team=self.team, dag=self.dag, source=self.view_node, target=self.metric_node)
        self.url = f"/api/environments/{self.team.id}/data_modeling_nodes/"

    def test_list_serializes_the_metric_reference(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        serialized = next(node for node in response.json()["results"] if node["id"] == str(self.metric_node.id))
        self.assertEqual(serialized["type"], NodeType.METRIC)
        self.assertEqual(serialized["metric_id"], str(self.metric_node.metric_id))
        self.assertIsNone(serialized["lineage_issue"])

    @parameterized.expand(
        [
            ("sync_failed", {"degraded_sync": {"error": "boom", "at": "2026-09-15T00:00:00Z"}}, "boom"),
            ("unresolved", {"unresolved": {"names": ["gone", "also_gone"], "at": None}}, "gone, also_gone"),
        ]
    )
    def test_list_reports_a_lineage_issue(self, kind, system, expected_detail):
        self.metric_node.properties = {"system": system}
        self.metric_node.save()

        response = self.client.get(self.url)

        serialized = next(node for node in response.json()["results"] if node["id"] == str(self.metric_node.id))
        self.assertEqual(serialized["lineage_issue"]["kind"], kind)
        self.assertEqual(serialized["lineage_issue"]["detail"], expected_detail)

    def test_lineage_by_metric_id_returns_the_upstream_view_and_table(self):
        response = self.client.get(f"{self.url}lineage/?metric_id={self.metric_node.metric_id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        node_ids = {node["id"] for node in response.json()["nodes"]}
        self.assertEqual(node_ids, {str(self.metric_node.id), str(self.view_node.id), str(self.table_node.id)})

    @parameterized.expand(["run", "materialize"])
    def test_a_metric_node_cannot_be_executed(self, action):
        response = self.client.post(f"{self.url}{self.metric_node.id}/{action}/", {"direction": "upstream"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("metric", response.json()["error"].lower())

    def test_a_metric_node_cannot_be_deleted_through_the_api(self):
        response = self.client.delete(f"{self.url}{self.metric_node.id}/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(Node.objects.filter(id=self.metric_node.id).exists())

    def test_a_metric_node_cannot_be_retyped_to_table(self):
        # metric_id is read-only, so a retype to table would leave it set and reach
        # node_backing_reference_matches_type as an uncaught IntegrityError.
        response = self.client.patch(f"{self.url}{self.metric_node.id}/", data={"type": NodeType.TABLE}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.metric_node.refresh_from_db()
        self.assertEqual(self.metric_node.type, NodeType.METRIC)

    @parameterized.expand(["name", "description"])
    def test_a_metric_node_cannot_be_updated_through_the_api(self, field):
        before = getattr(self.metric_node, field, None)

        response = self.client.patch(f"{self.url}{self.metric_node.id}/", data={field: "changed"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.metric_node.refresh_from_db()
        self.assertEqual(getattr(self.metric_node, field, None), before)

    def test_an_edge_into_a_metric_node_cannot_be_deleted_through_the_api(self):
        edge = Edge.objects.get(target=self.metric_node)

        response = self.client.delete(f"/api/environments/{self.team.id}/data_modeling_edges/{edge.id}/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(Edge.objects.filter(id=edge.id).exists())

    @parameterized.expand(
        [
            ("node", "data_modeling_nodes", {"name": "sneaky", "type": NodeType.TABLE}),
            ("edge", "data_modeling_edges", {"properties": {}}),
        ]
    )
    def test_nodes_and_edges_cannot_be_created_through_the_api(self, _name, endpoint, payload):
        nodes_before, edges_before = Node.objects.count(), Edge.objects.count()

        response = self.client.post(f"/api/environments/{self.team.id}/{endpoint}/", data=payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual((Node.objects.count(), Edge.objects.count()), (nodes_before, edges_before))

    def test_a_node_cannot_be_retyped_through_the_api(self):
        response = self.client.patch(f"{self.url}{self.table_node.id}/", data={"type": NodeType.VIEW}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.table_node.refresh_from_db()
        self.assertEqual(self.table_node.type, NodeType.TABLE)


@pytest.mark.ee
class TestMetricNodeVisibility(WarehouseAccessControlTestMixin):
    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.dag = DAG.objects.create(team=self.team, name=f"posthog_{self.team.id}")
        self.view_node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            saved_query=DataWarehouseSavedQuery.objects.create(
                name="accounts", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
            ),
            type=NodeType.VIEW,
        )
        self.metric_node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="weekly_active_accounts",
            type=NodeType.METRIC,
            metric_id=uuid4(),
        )
        self.edge = Edge.objects.create(team=self.team, dag=self.dag, source=self.view_node, target=self.metric_node)
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)

    def _catalog_access(self, access_level: str) -> None:
        if access_level == "none":
            self._create_project_default(resource="data_catalog", access_level="none")
        else:
            self._create_access_control(self.viewer_user, resource="data_catalog", access_level=access_level)

    @parameterized.expand(
        [
            ("nodes_hidden", "none", False),
            ("nodes_visible", "viewer", True),
        ]
    )
    def test_nodes_are_visible_only_with_catalog_access(self, _name, catalog_access, expected_visible):
        self._catalog_access(catalog_access)

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/")

        node_ids = {node["id"] for node in response.json()["results"]}
        self.assertEqual(str(self.metric_node.id) in node_ids, expected_visible)
        self.assertIn(str(self.view_node.id), node_ids)

    @parameterized.expand(
        [
            ("edges_hidden", "none", False),
            ("edges_visible", "viewer", True),
        ]
    )
    def test_edges_are_visible_only_with_catalog_access(self, _name, catalog_access, expected_visible):
        self._catalog_access(catalog_access)

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_edges/")

        edges = {edge["id"]: edge for edge in response.json()["results"]}
        self.assertEqual(str(self.edge.id) in edges, expected_visible)
        if expected_visible:
            self.assertEqual(
                edges[str(self.edge.id)],
                {"id": str(self.edge.id), "source_id": str(self.edge.source_id), "target_id": str(self.edge.target_id)},
            )

    @parameterized.expand(
        [
            ("counts_hidden", "none", 0),
            ("counts_visible", "viewer", 1),
        ]
    )
    def test_downstream_count_never_reports_a_metric_the_reader_cannot_see(self, _name, catalog_access, expected):
        self._catalog_access(catalog_access)

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/")

        view = next(node for node in response.json()["results"] if node["id"] == str(self.view_node.id))
        self.assertEqual(view["downstream_count"], expected)

    @parameterized.expand(
        [
            ("lineage_hidden", "none", False),
            ("lineage_visible", "viewer", True),
        ]
    )
    def test_lineage_shows_metric_nodes_only_with_catalog_access(self, _name, catalog_access, expected_visible):
        self._catalog_access(catalog_access)

        response = self.client.get(
            f"/api/environments/{self.team.id}/data_modeling_nodes/lineage/?node_id={self.view_node.id}"
        )

        payload = response.json()
        node_ids = {node["id"] for node in payload["nodes"]}
        self.assertEqual(str(self.metric_node.id) in node_ids, expected_visible)
        self.assertEqual(len(payload["edges"]) == 1, expected_visible)


@pytest.mark.ee
class TestNodeDescription(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.dag = DAG.objects.create(team=self.team, name=f"posthog_{self.team.id}")
        self.saved_query = DataWarehouseSavedQuery.objects.create(
            name="orders_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        self.view_node = Node.objects.create(
            team=self.team, dag=self.dag, saved_query=self.saved_query, type=NodeType.VIEW
        )

    def _url(self, node: Node | None = None) -> str:
        base = f"/api/projects/{self.team.id}/data_modeling_nodes/"
        return f"{base}{node.id}/" if node else base

    def _table_node(self, name: str = "orders") -> tuple[DataWarehouseTable, Node]:
        table = DataWarehouseTable.objects.create(
            team=self.team, name=name, format="Parquet", url_pattern="https://bucket.s3/data/*"
        )
        node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name=name,
            type=NodeType.TABLE,
            properties={"warehouse_table_id": str(table.id)},
        )
        return table, node

    def _view_annotation(self, description: str, source: str, saved_query=None):
        return DataWarehouseSavedQueryColumnAnnotation.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            saved_query=saved_query or self.saved_query,
            column_name="",
            description=description,
            description_source=source,
        )

    def test_view_node_reads_the_annotation_and_its_source(self):
        self._view_annotation("AI text", DataWarehouseSavedQueryColumnAnnotation.DescriptionSource.AI_GENERATED)

        response = self.client.get(self._url(self.view_node))

        self.assertEqual(response.json()["description"], "AI text")
        self.assertEqual(response.json()["description_source"], "ai_generated")

    def test_view_node_write_stores_a_user_edit_longer_than_the_old_limit(self):
        self._view_annotation("AI text", DataWarehouseSavedQueryColumnAnnotation.DescriptionSource.AI_GENERATED)
        text = "x" * 2000

        response = self.client.patch(self._url(self.view_node), {"description": text}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["description"], text)
        self.assertEqual(response.json()["description_source"], "user_edited")
        annotation = DataWarehouseSavedQueryColumnAnnotation.objects.for_team(self.team.id).get(
            saved_query=self.saved_query, column_name=""
        )
        self.assertTrue(annotation.is_user_edited)

    def test_empty_description_deletes_the_annotation(self):
        self._view_annotation("Text", DataWarehouseSavedQueryColumnAnnotation.DescriptionSource.USER_EDITED)

        response = self.client.patch(self._url(self.view_node), {"description": ""}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["description"], "")
        self.assertFalse(
            DataWarehouseSavedQueryColumnAnnotation.objects.for_team(self.team.id)
            .filter(saved_query=self.saved_query, column_name="")
            .exists()
        )

    def test_table_node_prefers_the_annotation_over_the_schema_description(self):
        table, node = self._table_node()
        source = ExternalDataSource.objects.create(
            source_id="src", connection_id="conn", team=self.team, source_type="Stripe"
        )
        ExternalDataSchema.objects.create(
            name="orders", team=self.team, source=source, table=table, description="Source text"
        )

        before = self.client.get(self._url(node)).json()
        written = self.client.patch(self._url(node), {"description": "Curated text"}, format="json")

        self.assertEqual(before["description"], "Source text")
        self.assertIsNone(before["description_source"])
        self.assertEqual(written.json()["description"], "Curated text")
        self.assertTrue(
            WarehouseColumnAnnotation.objects.for_team(self.team.id)
            .filter(table=table, column_name="", description="Curated text", is_user_edited=True)
            .exists()
        )

        cleared = self.client.patch(self._url(node), {"description": ""}, format="json")

        self.assertEqual(cleared.json()["description"], "Source text")
        self.assertIsNone(cleared.json()["description_source"])

    @parameterized.expand([("native", {}), ("malformed_table_id", {"warehouse_table_id": 123})])
    def test_table_node_without_a_warehouse_table_refuses_a_description(self, _name, properties):
        node = Node.objects.create(
            team=self.team, dag=self.dag, name="events", type=NodeType.TABLE, properties=properties
        )

        read = self.client.get(self._url(node))
        written = self.client.patch(self._url(node), {"description": "Text"}, format="json")

        self.assertEqual(read.json()["description"], "")
        self.assertEqual(written.status_code, status.HTTP_400_BAD_REQUEST)


class TestNodeAccessControl(WarehouseAccessControlTestMixin):
    # NodeViewSet is scope_object = "INTERNAL", so AccessControlPermission does not gate it on any
    # resource — the actions re-apply warehouse RBAC by hand. warehouse_view inherits from
    # warehouse_objects, so grant at the umbrella.
    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.dag = DAG.objects.create(team=self.team, name=f"posthog_{self.team.id}")
        self.node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            saved_query=DataWarehouseSavedQuery.objects.create(
                name="suspended_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
            ),
            type=NodeType.VIEW,
        )
        mark_node_suspended(self.node, engine="clickhouse", reason="boom", job_id=str(uuid4()), fingerprint=None)
        self.node.save()

    def _list_url(self) -> str:
        return f"/api/environments/{self.team.id}/data_modeling_nodes/"

    @parameterized.expand(
        [
            ("viewer", status.HTTP_403_FORBIDDEN),
            ("editor", status.HTTP_200_OK),
        ]
    )
    def test_resume_requires_warehouse_write_access(self, access_level, expected_status):
        user = self.viewer_user if access_level == "viewer" else self.editor_user
        self._create_access_control(user, access_level=access_level)
        self.client.force_login(user)

        response = self.client.post(f"{self._list_url()}{self.node.id}/resume/")

        self.assertEqual(response.status_code, expected_status)
        self.node.refresh_from_db()
        self.assertEqual(suspension_state(self.node) == {}, expected_status == status.HTTP_200_OK)

    @parameterized.expand(
        [
            ("viewer", status.HTTP_403_FORBIDDEN),
            ("editor", status.HTTP_200_OK),
        ]
    )
    def test_setting_a_cadence_requires_warehouse_write_access(self, access_level, expected_status):
        user = self.viewer_user if access_level == "viewer" else self.editor_user
        self._create_access_control(user, access_level=access_level)
        self.client.force_login(user)

        with patch("products.data_modeling.backend.logic.schedule_reconcile.maybe_reconcile_dag"):
            response = self.client.patch(
                f"{self._list_url()}{self.node.id}/", data={"sync_frequency": "24hour", "pinned": True}, format="json"
            )

        self.assertEqual(response.status_code, expected_status)
        self.node.refresh_from_db()
        self.assertEqual(get_declared_pin(self.node), expected_status == status.HTTP_200_OK)

    def test_pin_bounds_do_not_name_a_downstream_view_the_member_is_denied(self):
        consumer = Node.objects.create(
            team=self.team,
            dag=self.dag,
            saved_query=DataWarehouseSavedQuery.objects.create(
                name="hidden_consumer", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
            ),
            type=NodeType.MAT_VIEW,
        )
        Edge.objects.create(team=self.team, dag=self.dag, source=self.node, target=consumer)
        set_declared_target(consumer, timedelta(hours=6))
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(
            self.editor_user, resource="warehouse_view", resource_id=str(consumer.saved_query_id), access_level="none"
        )
        self.client.force_login(self.editor_user)

        response = self.client.get(f"{self._list_url()}{self.node.id}/frequency_bounds/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        options = {option["cadence"]: option for option in response.json()["options"]}
        self.assertEqual(options["24hour"]["pin_blocked_by"], {"id": None, "name": None})
        self.assertEqual(options["24hour"]["delays_if_pinned"], [])
        self.assertNotIn("hidden_consumer", response.content.decode())
        self.assertNotIn(str(consumer.id), response.content.decode())

    @parameterized.expand(
        [
            ("node_viewer", "node", "viewer", status.HTTP_403_FORBIDDEN),
            ("node_editor", "node", "editor", status.HTTP_204_NO_CONTENT),
            ("edge_viewer", "edge", "viewer", status.HTTP_403_FORBIDDEN),
            ("edge_editor", "edge", "editor", status.HTTP_204_NO_CONTENT),
        ]
    )
    def test_deleting_requires_warehouse_write_access(self, _name, deleted, access_level, expected_status):
        source = Node.objects.create(team=self.team, dag=self.dag, name="events", type=NodeType.TABLE)
        edge = Edge.objects.create(team=self.team, dag=self.dag, source=source, target=self.node)
        user = self.viewer_user if access_level == "viewer" else self.editor_user
        self._create_access_control(user, access_level=access_level)
        self.client.force_login(user)
        target: Node | Edge = self.node if deleted == "node" else edge
        if deleted == "node":
            url = f"{self._list_url()}{self.node.id}/"
        else:
            url = f"/api/environments/{self.team.id}/data_modeling_edges/{edge.id}/"

        response = self.client.delete(url)

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(
            type(target).objects.filter(pk=target.pk).exists(), expected_status == status.HTTP_403_FORBIDDEN
        )

    def test_description_is_withheld_from_a_member_denied_the_view(self):
        assert self.node.saved_query is not None
        DataWarehouseSavedQueryColumnAnnotation.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            saved_query=self.node.saved_query,
            column_name="",
            description="Private text",
            description_source=DataWarehouseSavedQueryColumnAnnotation.DescriptionSource.USER_EDITED,
        )
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(
            self.editor_user, resource="warehouse_view", resource_id=str(self.node.saved_query_id), access_level="none"
        )
        self.client.force_login(self.editor_user)

        response = self.client.get(self._list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("Private text", response.content.decode())

    def _described_view_and_table(self, name: str) -> tuple[DataWarehouseTable, Node]:
        saved_query = DataWarehouseSavedQuery.objects.create(
            name=f"{name}_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        Node.objects.create(team=self.team, dag=self.dag, saved_query=saved_query, type=NodeType.VIEW)
        DataWarehouseSavedQueryColumnAnnotation.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            saved_query=saved_query,
            column_name="",
            description=f"{name} view text",
            description_source=DataWarehouseSavedQueryColumnAnnotation.DescriptionSource.USER_EDITED,
        )
        table = DataWarehouseTable.objects.create(
            team=self.team, name=f"{name}_table", format="Parquet", url_pattern="https://bucket.s3/data/*"
        )
        source = ExternalDataSource.objects.create(
            source_id=f"{name}_src", connection_id=f"{name}_conn", team=self.team, source_type="Stripe"
        )
        ExternalDataSchema.objects.create(
            name=f"{name}_table", team=self.team, source=source, table=table, description=f"{name} source text"
        )
        node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name=f"{name}_table",
            type=NodeType.TABLE,
            properties={"warehouse_table_id": str(table.id)},
        )
        return table, node

    def test_list_loads_descriptions_without_one_query_per_node(self):
        self._create_access_control(self.editor_user, access_level="editor")
        self.client.force_login(self.editor_user)
        self._described_view_and_table("first")
        self.client.get(self._list_url())
        with CaptureQueriesContext(connection) as baseline:
            self.client.get(self._list_url())

        for index in range(3):
            self._described_view_and_table(f"more_{index}")
        with CaptureQueriesContext(connection) as larger:
            response = self.client.get(self._list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("more_2 view text", response.content.decode())
        self.assertIn("more_2 source text", response.content.decode())
        self.assertEqual(len(larger.captured_queries), len(baseline.captured_queries))

    def test_table_description_is_withheld_from_a_member_denied_the_table(self):
        table, node = self._described_view_and_table("private")
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(
            self.editor_user, resource="warehouse_table", resource_id=str(table.id), access_level="none"
        )
        self.client.force_login(self.editor_user)

        listed = self.client.get(self._list_url())
        detail = self.client.get(f"{self._list_url()}{node.id}/")

        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        self.assertNotIn("private source text", listed.content.decode())
        self.assertIn("private view text", listed.content.decode())
        self.assertEqual(detail.json()["description"], "")

    def test_table_description_write_refuses_a_member_denied_the_table(self):
        table = DataWarehouseTable.objects.create(
            team=self.team, name="orders", format="Parquet", url_pattern="https://bucket.s3/data/*"
        )
        node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="orders",
            type=NodeType.TABLE,
            properties={"warehouse_table_id": str(table.id)},
        )
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(
            self.editor_user, resource="warehouse_table", resource_id=str(table.id), access_level="none"
        )
        self.client.force_login(self.editor_user)

        response = self.client.patch(f"{self._list_url()}{node.id}/", {"description": "Text"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(WarehouseColumnAnnotation.objects.for_team(self.team.id).filter(table=table).exists())

    @parameterized.expand(
        [("update_node",), ("update_edge",), ("delete_node",), ("delete_edge",), ("resume",), ("materialize",)]
    )
    @patch("products.data_modeling.backend.logic.node_materialization.sync_connect")
    def test_write_actions_refuse_a_member_denied_the_view(self, action, mock_sync_connect):
        source = Node.objects.create(team=self.team, dag=self.dag, name="events", type=NodeType.TABLE)
        edge = Edge.objects.create(team=self.team, dag=self.dag, source=source, target=self.node)
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(
            self.editor_user, resource="warehouse_view", resource_id=str(self.node.saved_query_id), access_level="none"
        )
        self.client.force_login(self.editor_user)
        node_url = f"{self._list_url()}{self.node.id}/"
        edge_url = f"/api/environments/{self.team.id}/data_modeling_edges/{edge.id}/"

        if action == "update_node":
            response = self.client.patch(node_url, {"description": "changed"}, format="json")
        elif action == "update_edge":
            response = self.client.patch(edge_url, {"properties": {"changed": True}}, format="json")
        elif action == "delete_node":
            response = self.client.delete(node_url)
        elif action == "delete_edge":
            response = self.client.delete(edge_url)
        else:
            response = self.client.post(f"{node_url}{action}/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        edge.refresh_from_db()
        self.assertEqual(edge.properties, {})
        self.node.refresh_from_db()
        self.assertFalse(
            DataWarehouseSavedQueryColumnAnnotation.objects.for_team(self.team.id)
            .filter(saved_query=self.node.saved_query, description="changed")
            .exists()
        )
        self.assertNotEqual(suspension_state(self.node), {})
        mock_sync_connect.assert_not_called()

    @parameterized.expand(
        [
            ("list_granted", False, "viewer", status.HTTP_200_OK),
            ("list_denied", False, None, status.HTTP_403_FORBIDDEN),
            ("retrieve_granted", True, "viewer", status.HTTP_200_OK),
            ("retrieve_denied", True, None, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_reading_nodes_requires_warehouse_read_access(self, _name, detail, access_level, expected_status):
        # The serialized `suspended` state carries the raw materialization error, so a project member
        # denied warehouse access must not be able to read nodes at all.
        if access_level is None:
            self._create_project_default(access_level="none")
        else:
            self._create_access_control(self.viewer_user, access_level=access_level)
        self.client.force_login(self.viewer_user)

        response = self.client.get(f"{self._list_url()}{self.node.id}/" if detail else self._list_url())

        self.assertEqual(response.status_code, expected_status)


class TestNodeWatching(WarehouseAccessControlTestMixin):
    resource = "warehouse_objects"

    def setUp(self):
        super().setUp()
        self.dag = DAG.objects.create(team=self.team, name=f"posthog_{self.team.id}")
        self.saved_query = DataWarehouseSavedQuery.objects.create(
            name="watched_view",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
            created_by=self.editor_user,
        )
        self.view_node = Node.objects.create(
            team=self.team, dag=self.dag, saved_query=self.saved_query, type=NodeType.VIEW
        )
        self._create_access_control(self.viewer_user, access_level="viewer")
        self._create_access_control(self.editor_user, access_level="editor")

    def _url(self, node: Node, action: str = "") -> str:
        return f"/api/environments/{self.team.id}/data_modeling_nodes/{node.id}/{action}"

    def _watching(self, node: Node) -> bool:
        detail = self.client.get(self._url(node)).json()["watching"]
        listed = next(
            entry
            for entry in self.client.get(f"/api/environments/{self.team.id}/data_modeling_nodes/").json()["results"]
            if entry["id"] == str(node.id)
        )["watching"]
        assert detail == listed
        return detail

    @parameterized.expand([("creator", "editor_user", True), ("non_creator", "viewer_user", False)])
    def test_watching_follows_watch_and_unwatch(self, _name, user_attr, watches_by_default):
        self.client.force_login(getattr(self, user_attr))
        assert self._watching(self.view_node) is watches_by_default

        response = self.client.post(self._url(self.view_node, "watch/"))
        assert (response.status_code, response.json()) == (status.HTTP_200_OK, {"watching": True})
        assert self._watching(self.view_node) is True

        response = self.client.post(self._url(self.view_node, "unwatch/"))
        assert (response.status_code, response.json()) == (status.HTTP_200_OK, {"watching": False})
        assert self._watching(self.view_node) is False

    @parameterized.expand([("watch", status.HTTP_403_FORBIDDEN), ("unwatch", status.HTTP_200_OK)])
    def test_a_view_the_caller_cannot_read_can_be_unwatched_but_not_watched(self, action, expected_status):
        self._create_access_control(
            self.viewer_user, resource="warehouse_view", resource_id=str(self.saved_query.id), access_level="none"
        )
        self.client.force_login(self.viewer_user)

        response = self.client.post(self._url(self.view_node, f"{action}/"))

        assert response.status_code == expected_status
        subscribed = NodeSubscription.objects.for_team(self.team.id).filter(user=self.viewer_user, subscribed=True)
        assert not subscribed.exists()

    @parameterized.expand([("the_view", "warehouse_view"), ("a_table_it_reads", "warehouse_table")])
    def test_skip_eligibility_refuses_a_caller_who_cannot_read(self, _name, denied_resource):
        table = DataWarehouseTable.objects.create(
            team=self.team,
            name="orders",
            format="Parquet",
            credential=DataWarehouseCredential.objects.create(team=self.team, access_key="fake", access_secret="fake"),
            url_pattern="https://example.com/orders/*.parquet",
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "schema_valid": True}},
        )
        self.saved_query.query = {"query": "SELECT id FROM orders", "kind": "HogQLQuery"}
        self.saved_query.save()
        self.view_node.type = NodeType.MAT_VIEW
        self.view_node.save(update_fields=["type"])
        denied_id = self.saved_query.id if denied_resource == "warehouse_view" else table.id
        self._create_access_control(
            self.viewer_user, resource=denied_resource, resource_id=str(denied_id), access_level="none"
        )
        self.client.force_login(self.viewer_user)

        with patch("posthog.hogql.database.database._evaluate_warehouse_access_control_flag", return_value=True):
            response = self.client.get(self._url(self.view_node, "skip_unchanged_eligibility/"))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "eligible" not in response.json()

    def test_a_metric_hidden_after_access_loss_can_still_be_unwatched(self):
        metric = Node.objects.create(
            team=self.team, dag=self.dag, name="revenue", type=NodeType.METRIC, metric_id=uuid4()
        )
        self.client.force_login(self.viewer_user)
        assert self.client.post(self._url(metric, "watch/")).status_code == status.HTTP_200_OK
        self._create_access_control(self.viewer_user, resource="data_catalog", access_level="none")

        response = self.client.post(self._url(metric, "unwatch/"))

        assert (response.status_code, response.json()) == (status.HTTP_200_OK, {"watching": False})
        subscribed = NodeSubscription.objects.for_team(self.team.id).filter(user=self.viewer_user, subscribed=True)
        assert not subscribed.exists()

    def test_a_node_without_a_saved_query_can_be_watched(self):
        table_node = Node.objects.create(team=self.team, dag=self.dag, name="events", type=NodeType.TABLE)
        self.client.force_login(self.viewer_user)

        response = self.client.post(self._url(table_node, "watch/"))

        assert (response.status_code, response.json()) == (status.HTTP_200_OK, {"watching": True})

    def test_a_node_of_a_deleted_view_is_not_found(self):
        self.saved_query.deleted = True
        self.saved_query.save()
        self.client.force_login(self.editor_user)

        response = self.client.post(self._url(self.view_node, "watch/"))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not NodeSubscription.objects.for_team(self.team.id).exists()


class TestEdgeViewSet(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.dag_id = f"posthog_{self.team.id}"
        self.dag = DAG.objects.create(team=self.team, name=self.dag_id)

        self.source_node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            name="events",
            type=NodeType.TABLE,
        )

        self.saved_query = DataWarehouseSavedQuery.objects.create(
            name="test_view",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
        )

        self.target_node = Node.objects.create(
            team=self.team,
            dag=self.dag,
            saved_query=self.saved_query,
            type=NodeType.VIEW,
        )

        self.edge = Edge.objects.create(
            team=self.team,
            dag=self.dag,
            source=self.source_node,
            target=self.target_node,
        )

    def test_list_edges(self):
        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_edges/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)

        edge = response.json()["results"][0]
        self.assertEqual(edge["source_id"], str(self.source_node.id))
        self.assertEqual(edge["target_id"], str(self.target_node.id))

    def test_list_edges_query_count_does_not_grow_with_edges(self):
        url = f"/api/environments/{self.team.id}/data_modeling_edges/"
        self.client.get(url)
        with CaptureQueriesContext(connection) as baseline:
            self.client.get(url)

        for i in range(5):
            target = Node.objects.create(team=self.team, dag=self.dag, name=f"table_{i}", type=NodeType.TABLE)
            Edge.objects.create(team=self.team, dag=self.dag, source=self.source_node, target=target)

        with CaptureQueriesContext(connection) as grown:
            response = self.client.get(url)

        self.assertEqual(response.json()["count"], 6)
        self.assertEqual(len(grown.captured_queries), len(baseline.captured_queries))

    def test_list_edges_filters_by_team(self):
        other_team = Team.objects.create(organization=self.organization)
        other_dag = DAG.objects.create(team=other_team, name=f"posthog_{other_team.id}")
        other_source = Node.objects.create(
            team=other_team,
            dag=other_dag,
            name="other_events",
            type=NodeType.TABLE,
        )
        other_target = Node.objects.create(
            team=other_team,
            dag=other_dag,
            name="other_view",
            type=NodeType.TABLE,
        )
        Edge.objects.create(
            team=other_team,
            dag=other_dag,
            source=other_source,
            target=other_target,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/data_modeling_edges/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 1)

    def _create_managed_edge(self) -> Edge:
        dag = DAG.get_or_create_default(self.team)
        source = Node.objects.create(team=self.team, dag=dag, name="m_events", type=NodeType.TABLE)
        sq = DataWarehouseSavedQuery.objects.create(
            name="m_view",
            team=self.team,
            query={"query": "SELECT 1", "kind": "HogQLQuery"},
            managed_viewset=_managed_viewset(self.team),
        )
        target = Node.objects.create(team=self.team, dag=dag, saved_query=sq, type=NodeType.VIEW)
        return Edge.objects.create(team=self.team, dag=dag, source=source, target=target, properties={"a": 1})

    def test_cannot_delete_edge_into_managed_view(self):
        edge = self._create_managed_edge()

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.delete(f"/api/environments/{self.team.id}/data_modeling_edges/{edge.id}/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(Edge.objects.filter(id=edge.id).exists())

    def test_cannot_patch_edge_into_managed_view(self):
        edge = self._create_managed_edge()

        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                f"/api/environments/{self.team.id}/data_modeling_edges/{edge.id}/",
                data={"properties": {"a": 2}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        edge.refresh_from_db()
        self.assertEqual(edge.properties, {"a": 1})
